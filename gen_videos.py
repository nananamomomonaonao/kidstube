"""許可リストの各チャンネルの新着フィード(RSS)から動画一覧を集め、videos.js を作る。
1チャンネルあたり、ショートを除いた動画を最新15本＋ショートを少し。
あわせて、検索用に概要欄の文とハッシュタグを search.js にまとめる（検索したときだけ読み込まれる）。使い方: python3 tools/gen_videos.py（GitHub Actions からは毎日自動で実行）"""
import html, json, os, re, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
# channels.js のある場所を基準にする（手元では tools/ の1つ上、GitHub上では同じ階層）
ROOT = HERE if os.path.exists(os.path.join(HERE, "channels.js")) else os.path.dirname(HERE)
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"
src = open(os.path.join(ROOT, "channels.js"), encoding="utf-8").read()
channels = json.loads(re.search(r"window\.CHANNELS = (\[.*\]);", src, re.S).group(1))

# タイトルの除外ワード（ng_words.txt、1行1つの正規表現）
ng_path = os.path.join(ROOT, "ng_words.txt")
ng_pats = [l.strip() for l in open(ng_path, encoding="utf-8") if l.strip() and not l.startswith("#")] if os.path.exists(ng_path) else []
NG = re.compile("|".join("(?:%s)" % p for p in ng_pats), re.I) if ng_pats else None

def get_feed(url):
    for attempt in range(3):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=25).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return ""            # その種類の動画が1本もないチャンネル
            time.sleep(1 + attempt)
        except Exception:
            time.sleep(1 + attempt)
    return None

def parse(x):
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", x, re.S):
        vid = re.search(r"<yt:videoId>([\w-]{11})</yt:videoId>", e)
        title = re.search(r"<title>(.*?)</title>", e, re.S)
        pub = re.search(r"<published>([^<]+)</published>", e)
        link = re.search(r'<link rel="alternate" href="([^"]+)"', e)
        views = re.search(r'<media:statistics views="(\d+)"', e)
        desc = re.search(r"<media:description>(.*?)</media:description>", e, re.S)
        if not (vid and title and pub):
            continue
        ts = int(datetime.fromisoformat(pub.group(1)).timestamp())
        out.append([vid.group(1), html.unescape(title.group(1)).strip(), ts,
                    1 if link and "/shorts/" in link.group(1) else 0, int(views.group(1)) if views else 0,
                    html.unescape(desc.group(1)) if desc else ""])
    return out

LONGS, SHORTS = 15, 6   # 1チャンネルあたり：ふつうの動画を最新15本＋ショートを少し

def fetch(c):
    # ふつうの新着フィード（ショートも生配信も混ざる）と、長い動画だけのフィード（UULF…）の両方を見る。
    # ショートを除いた動画を最新15本そろえるため。ショートしかないチャンネルは、ショートを最新15本。
    main = get_feed("https://www.youtube.com/feeds/videos.xml?channel_id=" + c["id"])
    if main is None:
        return None
    lf = get_feed("https://www.youtube.com/feeds/videos.xml?playlist_id=UULF" + c["id"][2:]) or ""
    a = parse(main)
    longs = {v[0]: v for v in parse(lf)}
    for v in a:
        if not v[3]:
            longs.setdefault(v[0], v)
    longs = sorted(longs.values(), key=lambda v: -v[2])[:LONGS]
    if c.get("more"):
        # channels.js で "more": 1 を付けたチャンネルは、人気の動画（再生数の多い15本。UULP…）も入れる。昔の代表作を見られるようにするため
        have = {v[0] for v in longs}
        longs += [v for v in parse(get_feed("https://www.youtube.com/feeds/videos.xml?playlist_id=UULP" + c["id"][2:]) or "") if v[0] not in have and not v[3]]
    shorts = [v for v in a if v[3]]
    return longs + shorts[:SHORTS] if longs else shorts[:LONGS]

with ThreadPoolExecutor(8) as ex:
    res = list(ex.map(fetch, channels))

# YouTubeに弾かれて取れなかったチャンネルは、前回の一覧をそのまま使う（全体をやり直しにしない）。
# 以前は8割取れないと全体を失敗にしていて、混む時間帯の自動更新が毎回失敗していた。
old_by_ch, old_search = {}, {}
try:
    o = open(os.path.join(ROOT, "videos.js"), encoding="utf-8").read()
    o_ids = json.loads(re.search(r"window\.VIDEO_CH = (\[.*?\]);", o, re.S).group(1))
    for v in json.loads(re.search(r"window\.VIDEOS = (\[.*\]);", o, re.S).group(1)):
        old_by_ch.setdefault(o_ids[v[2]], []).append([v[0], v[1], v[3], v[4], v[5], ""])
    o = open(os.path.join(ROOT, "search.js"), encoding="utf-8").read()
    old_search = json.loads("{" + o.split("window.SEARCH = {", 1)[1].rsplit("};", 1)[0] + "}")
except Exception:
    pass
fresh = sum(1 for r in res if r is not None)
reused = set()
for i, (c, r) in enumerate(zip(channels, res)):
    if r is None and c["id"] in old_by_ch:
        res[i] = old_by_ch[c["id"]]
        reused.add(c["id"])

# 検索用の文：概要欄から、ハッシュタグと「その動画だけに書いてある行」を取り出す。
# どの動画にも同じことが書いてある行（SNSの案内、定型のあいさつ等）と、URLは外す。長すぎる分は切る。
TAG = re.compile(r"[#＃]([0-9A-Za-z_\u3040-\u30ff\u3400-\u9fff\uff10-\uff5a]+)")
URL = re.compile(r"https?://\S+")
def search_texts(vs):
    lines = [[l.strip() for l in URL.sub(" ", v[5]).splitlines() if l.strip()] for v in vs]
    seen = {}
    for ls in lines:
        for l in set(ls):
            seen[l] = seen.get(l, 0) + 1
    limit = 2 if len(vs) >= 4 else len(vs)          # 3本以上に出てくる行は定型文とみなす
    out = []
    for v, ls in zip(vs, lines):
        tags = []
        for t in TAG.findall(v[5]):
            if t not in tags and not t.isdigit():
                tags.append(t)
        body = " ".join(l for l in ls if seen[l] <= limit and not l.startswith(("#", "＃")))
        body = re.sub(r"\s+", " ", TAG.sub(" ", body)).strip()[:140]
        out.append((" ".join("#" + t for t in tags[:20]) + " " + body).strip())
    return out

# ほかのサイトでの再生を止めている動画・消えた動画は、クリックしても見られないので外す。
# YouTube公式の oEmbed に問い合わせ、401（埋め込み不可）/403（非公開）/404（削除）なら外す。
# 一度調べた動画は embed_cache.json に覚えておき、次からは新しい動画だけ調べる。
CACHE = os.path.join(ROOT, "embed_cache.json")
try:
    embed = json.load(open(CACHE, encoding="utf-8"))
except Exception:
    embed = {}
EMBED_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
def embed_ok(vid):
    # 1) oEmbed：401（埋め込み不可）/403（非公開）/404（削除）なら外す
    url = "https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v=" + vid
    ok = None
    for attempt in range(3):
        try:
            urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=15).read()
            ok = True
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                return 0
            time.sleep(2 + attempt * 3)
        except Exception:
            time.sleep(1 + attempt)
    if not ok:
        return None                   # 調べられなかった（次回また調べる。今回は外さない）
    # 2) 埋め込みプレーヤーのページ：年齢制限つき・ほかのサイトで再生できない動画は、ここで「再生不可」と出る
    for attempt in range(2):
        try:
            page = urllib.request.urlopen(urllib.request.Request("https://www.youtube.com/embed/" + vid, headers={
                "User-Agent": EMBED_UA, "Referer": "https://nananamomomonaonao.github.io/", "Accept-Language": "ja"}), timeout=20).read().decode("utf-8", "replace")
            m = re.search(r'previewPlayabilityStatus\\?":\{\\?"status\\?":\\?"(\w+)', page)
            if m:
                return 2 if m.group(1) == "OK" else 0
        except Exception:
            pass
        time.sleep(1 + attempt)
    return None
all_ids = [v[0] for r in res if r for v in r]
todo = [i for i in all_ids if embed.get(i) not in (0, 2)]      # 2＝両方の調べ方で再生できると確かめた動画
with ThreadPoolExecutor(12) as ex:
    for i, ok in zip(todo, ex.map(embed_ok, todo)):
        if ok is not None:
            embed[i] = ok
embed = {i: embed[i] for i in all_ids if i in embed}      # 一覧から消えた動画の記録は捨てる
json.dump(embed, open(CACHE, "w", encoding="utf-8"), separators=(",", ":"))
blocked = 0

ids, videos, failed, dropped, search = [], [], [], 0, {}
for c, r in zip(channels, res):
    if r is None:
        failed.append(c["name"])
        continue
    if not r:
        continue
    ids.append(c["id"])
    ci = len(ids) - 1
    texts = [old_search.get(v[0], "") for v in r] if c["id"] in reused else search_texts(r)
    for v, text in zip(r, texts):
        if NG and NG.search(v[1]):
            dropped += 1
            continue
        if embed.get(v[0]) == 0:
            blocked += 1
            continue
        videos.append([v[0], v[1], ci, v[2], v[3], v[4]])
        if text:
            search[v[0]] = text

# 新しく取れたチャンネルがほとんど無いときは、今回は何も書きかえずに終わる（失敗扱いにはしない。次の回でまた試す）
if fresh < len(channels) * 0.05 or len(ids) < len(channels) * 0.8:
    print("今回はYouTubeからほとんど取れなかったので、一覧を更新しません（新しく取れた %d／前回のまま %d／全 %d チャンネル）" % (fresh, len(reused), len(channels)))
    raise SystemExit(0)

with open(os.path.join(ROOT, "videos.js"), "w", encoding="utf-8") as f:
    f.write("// tools/gen_videos.py が作るファイル。手で編集しない。\n")
    f.write("// VIDEO_CH: チャンネルIDの並び。VIDEOS: [動画ID, タイトル, VIDEO_CHの番号, 公開日時(秒), ショートか, 再生数]\n")
    f.write("window.VIDEOS_AT = %d;\n" % int(time.time()))
    f.write("window.VIDEO_CH = " + json.dumps(ids) + ";\n")
    f.write("window.VIDEOS = [\n" + ",\n".join(json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in videos) + "\n];\n")
with open(os.path.join(ROOT, "search.js"), "w", encoding="utf-8") as f:
    f.write("// tools/gen_videos.py が作るファイル。手で編集しない。検索用：動画ID → 概要欄のハッシュタグと、その動画だけの文\n")
    f.write("window.SEARCH = {\n" + ",\n".join(json.dumps(k) + ":" + json.dumps(v, ensure_ascii=False) for k, v in search.items()) + "\n};\n")
print("チャンネル", len(channels), "取得できた", len(ids), "動画", len(videos), "ショート", sum(v[4] for v in videos))
print("除外ワードで外した動画:", dropped, "／再生できないので外した動画:", blocked, "（今回調べた数", len(todo), "）")
print("新しく取れた:", fresh, "／前回の一覧をそのまま使った:", len(reused), "／取得失敗:", failed)
