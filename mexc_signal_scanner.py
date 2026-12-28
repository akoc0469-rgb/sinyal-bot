"""
MEXC vadeli 15 dakikalik YATAY KANAL TARAYICI (emir acmaz, API anahtari gerekmez)

- Tum USDT vadeli coinleri tarar, yatay kanal icinde alt-ust gidip gelenleri bulur.
- Sadece desteğe / dirence YAKLASAN ve o yone giden coinler icin uyari + kanal grafigi yollar.
Telegram: TELEGRAM_TOKEN ve TELEGRAM_CHAT_ID ortam degiskenleri.
Calistir: python mexc_signal_scanner.py --minutes 50     (GitHub Actions: 50 dk surekli tarar)
          python mexc_signal_scanner.py --once          (tek tarama)       kurulum: pip install ccxt matplotlib
"""
import io, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from statistics import median

import ccxt

# ================= AYARLAR =================
MIN_VOLUME = 100_000            # 24 saatlik minimum hacim (USDT)
MAX_COINS = 1500                # hacme gore en buyuk kac coin taransin
EXCLUDE = {"SQQQ", "TQQQ", "EWY", "QQQ", "SPY", "IWM",          # ETF
           "NGAS", "OIL", "USOIL", "UKOIL", "BRENT", "WTI", "XAU", "XAG", "GOLD", "SILVER", "COPPER", "PLATINUM"}  # emtia
# + adi STOCK ile biten hisse vadelileri de taranmaz. Kripto olmayan baska bir sey gorursen buraya adini ekle.
CANDLES, WINDOW = 280, 200      # cekilen mum sayisi (~70 saat), kanal analiz penceresi (~50 saat)
MIN_TOTAL = 6                   # destek + direnc toplam dokunus en az bu kadar olsun
RECENT = 30                     # son kac mumda fiyat bolgenin disina kapanmamis olmali
MIN_TOUCHES = 3                 # seviyenin en az kac dokunusu olmali
TOUCH_TOL = 0.004               # aday seviyeleri gruplama toleransi (%0,4)
MIN_SPREAD = 48                 # seviyenin ilk ve son dokunusu arasi en az kac mum (12 saat): kisa sureli seviye sayilmaz
MIN_WIDTH, MAX_WIDTH = 0.02, 0.10    # kanal genisligi: en az %2, en fazla %10
TOUCH_GAP = 6                   # ayni dokunus olayi sayilmasi icin mum araligi: 6 mum (1,5 saat) icindeki dokunuslar TEK sayilir
REVERSAL, LOOK = 0.4, 40        # gercek dokunus: sonraki 40 mumda kanal yuksekliginin en az %40'i kadar karsi yone donus olmali
ZONE_TOL = 0.12                 # destek/direnc BOLGE kalinligi: kanal yuksekliginin %12'si (gercek seviyeler tek cizgi degil bolgedir)
WIDTH_CANDLES = 5               # kanal genisligi, coinin normal mum boyunun en az 5 kati olmali (dar bolgeler = gurultu)
MIN_BOUNCES = 5                 # alt bolge <-> ust bolge arasinda en az kac gecis
MIN_INSIDE = 0.95               # kapanislarin en az %95'i kanal icinde (seviyeler net tutmali)
ONLY_WINDOW = True              # dokunuslar sadece analiz penceresinden sayilsin
ALT_MIN = 0.5                   # NET KANAL: dokunuslar sirayla alt-ust-alt-ust gitmeli (art arda ayni tarafa dokunuslar azami %50)
BALANCE = 0.6                   # SIMETRI: destek ve direnc dokunus sayisi dengeli olsun (az olan, cok olanin en az %60'i)
TIME_BAL = (0.30, 0.70)         # SIMETRI: kapanislarin kanal ortasinin ustunde kalma orani %30-%70 arasi olsun
REACT_MIN, REACT_RATIO = 0.55, 0.7   # SIMETRI: dokunuslardan sonra donus gucu (kanal yuksekliginin kaci) iki tarafta da yeterli ve benzer olsun
FAST = 0.6                      # son 2 saatte fiyat kanal yuksekliginin %60'indan fazla hizli gelmisse (kirilma gibi) uyari verme
MAX_DRIFT = 0.3                 # kanal yatay olmali (egim, kanal yuksekliginin en fazla %30'u)
AMP_LO, AMP_HI = 0.6, 1.67      # iki yarimin genlik orani (genisleyen/daralan kama ve ucgenleri ele)
WICK_CANDLES, WICK_OUT = 200, 0.6   # tum pencerede kanal disina kanal yuksekliginin %60'indan buyuk igne atan coin elenir (temiz kanalda buyuk igne olmaz)
NEAR_FRAC = 0.15                # seviyeye, kanal yuksekliginin en fazla %15'i kadar yaklasinca uyar
NEAR_MAX = 0.006                # ve ayni zamanda fiyatin en fazla %0,6'si kadar uzaklikta olsun (genis kanalda uzaktan uyarma)
ALERT_HOURS = 6                 # ayni coin + yon icin uyari en erken kac saat sonra tekrarlansin
PAUSE = 120                     # --minutes modunda taramalar arasi bekleme (saniye)
MAX_PHOTOS = 8                  # bir taramada en fazla kac erken uyari grafigi
# ===========================================

ex = ccxt.mexc({"enableRateLimit": True, "options": {"defaultType": "swap"}})
STATE = "state.json"
try:
    state = {k: v for k, v in json.load(open(STATE)).items() if time.time() - v < 48 * 3600}
except Exception:
    state = {}


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def tg(text):
    log(text)
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10)
        except Exception as e:
            log(f"Telegram gonderilemedi -> {e}")


def chart_png(a):
    """Kanal grafigi (mumlar + destek/direnc cizgileri) PNG olarak. matplotlib yoksa ya da hata olursa None."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        c = a["candles"][-WINDOW:]
        fig, ax = plt.subplots(figsize=(9, 5), dpi=90)
        fig.patch.set_facecolor("#131722")
        ax.set_facecolor("#131722")
        off = len(a["candles"]) - len(c)
        zt = ZONE_TOL * (a["res"] - a["sup"])
        for i, x in enumerate(c):
            col = "#26a69a" if x[4] >= x[1] else "#ef5350"
            ax.vlines(i, x[3], x[2], color=col, lw=0.8)
            ax.vlines(i, min(x[1], x[4]), max(x[1], x[4]), color=col, lw=2.4)
        ax.axhspan(a["sup"] - zt, a["sup"] + zt, color="#2962ff", alpha=0.28)      # destek bolgesi
        ax.axhspan(a["res"] - zt, a["res"] + zt, color="#ff6d00", alpha=0.28)      # direnc bolgesi
        ax.axhline(a["sup"], color="#2962ff", ls="--", lw=1.2)
        ax.axhline(a["res"], color="#ff6d00", ls="--", lw=1.2)
        ax.axhline(a["price"], color="#b2b5be", ls=":", lw=0.9)
        for i, v in a.get("ts", []):                                               # gercek dokunuslar
            if i >= off:
                ax.plot(i - off, v, marker="^", color="#2962ff", ms=8, mec="white", mew=0.8, ls="")
        for i, v in a.get("tr", []):
            if i >= off:
                ax.plot(i - off, v, marker="v", color="#ff6d00", ms=8, mec="white", mew=0.8, ls="")
        ax.set_title(f"{a['symbol'].split(':')[0]}  15dk  |  kanal %{a['width'] * 100:.1f}  |  "
                     f"destek {a['sn']} / direnc {a['rn']} dokunus  |  {a['bounces']} gidip gelme", color="white", fontsize=10)
        ax.tick_params(colors="#b2b5be", labelsize=8)
        ax.set_xticks([])
        for sp in ax.spines.values():
            sp.set_color("#2a2e39")
        ax.yaxis.tick_right()
        ax.margins(x=0.01)
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor(), bbox_inches="tight")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        log(f"Grafik uretilemedi -> {e}")
        return None


def tg_photo(png, caption):
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat and png):
        return False
    try:
        b = f"----kanal{int(time.time() * 1000)}"
        parts = []
        for k, v in (("chat_id", chat), ("caption", caption[:1000])):
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append((f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="kanal.png"\r\n'
                      f'Content-Type: image/png\r\n\r\n').encode() + png + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception as e:
        log(f"Telegram resim gonderilemedi -> {e}")
        return False


def candidates(points):
    """[(deger, mum_idx)] -> yakin degerleri gruplayip her grubun ortalamasini aday seviye olarak dondurur."""
    groups, cur = [], []
    for p in sorted(points):
        if cur and (p[0] - cur[0][0]) / cur[0][0] > TOUCH_TOL:
            groups.append(cur)
            cur = []
        cur.append(p)
    groups.append(cur)
    return [sum(v for v, _ in g) / len(g) for g in groups if g]


def touches(piv, level, zt, height, H, L, lower):
    """Bolgeye gercek dokunuslar [(mum_idx, deger)] ve her dokunustan sonraki donus gucu (kanal yuksekliginin kaci).
    Yakin dokunuslar tek olay sayilir, ardindan karsi yone belirgin donus sart."""
    out, exs = [], []
    for v, i in sorted(piv, key=lambda p: p[1]):
        if abs(v - level) > zt or (out and i - out[-1][0] < TOUCH_GAP):
            continue
        seg = H[i + 1:i + 1 + LOOK] if lower else L[i + 1:i + 1 + LOOK]
        ex_ = None
        if len(seg) >= 8:
            ex_ = ((max(seg) - level) if lower else (level - min(seg))) / height
            if ex_ < REVERSAL:
                continue                                # dokundu ama gercek bir donus olmadi (kucuk dalga)
        out.append((i, v))
        if ex_ is not None:
            exs.append(min(ex_, 1.5))
    return out, exs


def bounces(closes, sup, res):
    """Fiyatin kanalin alt %25'i ile ust %25'i arasinda kac kez gidip geldigi."""
    zone, count = None, 0
    for c in closes:
        p = (c - sup) / (res - sup)
        z = "lo" if p <= 0.25 else "hi" if p >= 0.75 else None
        if z and zone and z != zone:
            count += 1
        zone = z or zone
    return count


def find(H, L, C, price):
    """Yatay kanal ara (H,L,C = yuksek/dusuk/kapanis listeleri). Bulursa sozluk, yoksa None."""
    n = len(C)
    win = C[-WINDOW:]
    start = max(2, n - WINDOW) if ONLY_WINDOW else 2                          # sadece son 50 saatin dokunuslari sayilir (onceki cokus/toparlanma sayilmaz)
    lows = [(L[i], i) for i in range(start, n - 2) if L[i] == min(L[i - 2:i + 3])]
    highs = [(H[i], i) for i in range(start, n - 2) if H[i] == max(H[i - 2:i + 3])]
    lo_w, hi_w = min(L[-WINDOW:]), max(H[-WINDOW:])
    span = hi_w - lo_w
    sups = [s for s in candidates([p for p in lows if p[0] <= lo_w + 0.4 * span]) if s <= price * 1.01]
    ress = [r for r in candidates([p for p in highs if p[0] >= hi_w - 0.4 * span]) if r >= price * 0.99]
    third = len(win) // 3
    drift = abs(sum(win[-third:]) - sum(win[:third])) / third
    h = len(win) // 2
    q = lambda v, p: sorted(v)[int(p * (len(v) - 1))]
    r1, r2 = q(win[:h], .9) - q(win[:h], .1), q(win[h:], .9) - q(win[h:], .1)
    if r2 <= 0 or not AMP_LO <= r1 / r2 <= AMP_HI:
        return None                                     # genlik iki yarida cok farkli: kama / ucgen
    min_w = max(MIN_WIDTH, WIDTH_CANDLES * median((H[i] - L[i]) / C[i] for i in range(n - WINDOW, n)))
    segs = [win[k * third:(k + 1) * third] if k < 2 else win[2 * third:] for k in range(3)]
    best = None
    for sup in sups:                                   # en iyi destek-direnc cifti
        for res in ress:
            w = (res - sup) / sup
            if res <= sup or not min_w <= w <= MAX_WIDTH:
                continue
            height, zt = res - sup, ZONE_TOL * (res - sup)
            ts, es = touches(lows, sup, zt, height, H, L, True)      # destek bolgesine gercek dokunuslar
            tr, er = touches(highs, res, zt, height, H, L, False)    # direnc bolgesine gercek dokunuslar
            if len(ts) < MIN_TOUCHES or len(tr) < MIN_TOUCHES or len(ts) + len(tr) < MIN_TOTAL:
                continue
            if min(len(ts), len(tr)) < BALANCE * max(len(ts), len(tr)):
                continue                                # SIMETRI: bir taraf cok test edilmis, diger taraf az
            ev = sorted([(i, 0) for i, _ in ts] + [(i, 1) for i, _ in tr])
            if sum(x[1] != y[1] for x, y in zip(ev, ev[1:])) < ALT_MIN * (len(ev) - 1):
                continue                                # fiyat iki seviye arasinda gidip gelmiyor, ayni tarafta dolasiyor
            if len(es) >= 2 and len(er) >= 2:
                ms, mr = sum(es) / len(es), sum(er) / len(er)
                if min(ms, mr) < REACT_MIN or min(ms, mr) < REACT_RATIO * max(ms, mr):
                    continue                            # SIMETRI: bir tarafta donus zayif ya da iki taraf benzemiyor
            if any(t[-1][0] - t[0][0] < MIN_SPREAD or n - t[-1][0] > WINDOW for t in (ts, tr)):
                continue                                # seviye zamana yayilmamis ya da eski
            if min(C[-RECENT:]) < sup - zt or max(C[-RECENT:]) > res + zt:
                continue                                # son mumlar kanalin disinda
            if max(H[-WICK_CANDLES:]) > res + WICK_OUT * height or min(L[-WICK_CANDLES:]) < sup - WICK_OUT * height:
                continue                                # yakin zamanda kanal disina buyuk iğne
            inside = sum(sup - zt <= x <= res + zt for x in win) / len(win)
            if inside < MIN_INSIDE or drift / height > MAX_DRIFT:
                continue                                # kanal icinde degil ya da egimli
            up = sum(x > (sup + res) / 2 for x in win) / len(win)
            if not TIME_BAL[0] <= up <= TIME_BAL[1]:
                continue                                # SIMETRI: fiyat cogu zaman kanalin ust ya da alt yarisinda
            if not all(any((x - sup) / height <= 0.3 for x in s) and any((x - sup) / height >= 0.7 for x in s)
                       for s in segs):
                continue                                # her uc'te birde alt VE ust bolgeye ugramamis (sert hareket + sakin bolge)
            b = bounces(win, sup, res)
            if b < MIN_BOUNCES:
                continue
            if best is None or (len(ts) + len(tr), inside) > best[0]:
                best = ((len(ts) + len(tr), inside), sup, ts, res, tr, inside, b, zt)
    if not best:
        return None
    _, sup, ts, res, tr, inside, b, zt = best
    pos = (price - sup) / (res - sup)
    if not -ZONE_TOL <= pos <= 1 + ZONE_TOL:
        return None                                    # fiyat bolgenin de disinda (kirilim), kanal sayma
    prev = C[-4]                                       # 1 saat once
    near = min(NEAR_FRAC * (res - sup), NEAR_MAX * price)   # "yaklasiyor" mesafesi
    side = None
    if abs(price - C[-8]) > FAST * (res - sup):
        pass                                           # cok hizli geliyor (kirilma gibi): kanal gecerli ama uyari verme
    elif price - sup <= near and (price < prev or pos <= 0.05):
        side = "LONG"                                  # destege yakin ve asagi gidiyor
    elif res - price <= near and (price > prev or pos >= 0.95):
        side = "SHORT"                                 # dirence yakin ve yukari gidiyor
    return dict(sup=sup, res=res, zt=zt, sn=len(ts), rn=len(tr), ts=ts, tr=tr, inside=inside, width=(res - sup) / sup,
                bounces=b, pos=pos * 100, side=side)


def analyze(symbol, price):
    """Kanal varsa sozluk dondurur, yoksa None. side: LONG/SHORT (yaklasiyor) ya da None."""
    c = ex.fetch_ohlcv(symbol, "15m", limit=CANDLES + 1)[:-1]       # acik mumu at
    if len(c) < 60:
        return None
    H, L, C = ([x[i] for x in c] for i in (2, 3, 4))
    if min(L) <= 0:
        return None                                                 # bozuk veri
    r = find(H, L, C, price)
    return dict(r, symbol=symbol, price=price, candles=c) if r else None


def discover():
    """Hacmi yeterli tum USDT vadeli coinler [(sembol, fiyat)], hacme gore buyukten kucuge."""
    tickers, rows = ex.fetch_tickers(), []
    for sym, m in ex.markets.items():
        base = m.get("base") or ""
        if not (m.get("swap") and m.get("linear") and m.get("quote") == "USDT") or m.get("active") is False:
            continue
        if base.endswith("STOCK") or base in EXCLUDE:
            continue
        t = tickers.get(sym)
        if t and t.get("last") and (t.get("quoteVolume") or 0) >= MIN_VOLUME:
            rows.append((t["quoteVolume"], sym, t["last"]))
    return [(s, p) for _, s, p in sorted(rows, reverse=True)[:MAX_COINS]]


def alert_text(a):
    name = a["symbol"].split(":")[0]
    if a["side"] == "LONG":
        head, dist = f"{name} DESTEGE YAKLASIYOR (LONG adayi)", (a["price"] - a["sup"]) / a["price"]
    else:
        head, dist = f"{name} DIRENCE YAKLASIYOR (SHORT adayi)", (a["res"] - a["price"]) / a["price"]
    return (f"{head}\nFiyat: {a['price']:.6g} | Seviyeye uzaklik: %{dist * 100:.2f}\n"
            f"Destek {a['sup'] - a['zt']:.6g} - {a['sup'] + a['zt']:.6g} ({a['sn']} dokunus)\n"
            f"Direnc {a['res'] - a['zt']:.6g} - {a['res'] + a['zt']:.6g} ({a['rn']} dokunus)\n"
            f"Kanal %{a['width'] * 100:.1f} | {a['bounces']} gidip gelme | kapanislarin %{a['inside'] * 100:.0f}'i icinde")


def send(a, text):
    """Grafikle birlikte gonder; grafik olmazsa yazi olarak gonder."""
    png = chart_png(a)
    if png and tg_photo(png, text):
        log(text)
    else:
        tg(text)


def scan():
    log("Tarama basladi")
    try:
        coins = discover()
    except Exception as e:
        return log(f"Coin listesi alinamadi -> {e}")
    log(f"{len(coins)} coin taraniyor")
    found = []
    for sym, price in coins:
        try:
            a = analyze(sym, price)
        except Exception as e:
            log(f"{sym}: hata -> {e}")
            continue
        if a:
            found.append(a)
    found.sort(key=lambda a: a["sn"] + a["rn"] + a["bounces"], reverse=True)
    now = time.time()

    photos = 0
    for a in found:                                              # yaklasma uyarisi
        key = f"a|{a['symbol']}|{a['side']}"
        if a["side"] and now - state.get(key, 0) >= ALERT_HOURS * 3600:
            state[key] = now
            if photos < MAX_PHOTOS:
                send(a, alert_text(a))
                photos += 1
            else:
                tg(alert_text(a))

    if not found:
        log("Su an kriterlere uyan kanal yok.")
    try:
        json.dump(state, open(STATE, "w"))
    except Exception as e:
        log(f"State kaydedilemedi -> {e}")


if __name__ == "__main__":
    ex.load_markets()
    if "--minutes" in sys.argv:                          # belirtilen sure boyunca arka arkaya tara (GitHub Actions icin)
        end = time.time() + float(sys.argv[sys.argv.index("--minutes") + 1]) * 60
        while True:
            try:
                scan()
            except Exception as e:
                log(f"Tarama hatasi -> {e}")
            if time.time() + PAUSE >= end:
                break
            time.sleep(PAUSE)
    elif "--once" in sys.argv:
        scan()
    else:
        while True:
            scan()
            time.sleep(900 - time.time() % 900 + 5)
