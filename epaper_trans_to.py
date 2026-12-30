#!/usr/bin/env python3
"""
Good Display DMN036EW (400x600, Spectra 6) 書き込みスクリプト改訂版。

FMSC NFC Protocol (DMN036EW 向けに Good Display が配布) との照合メモ:
  - D2: P1=画像インデックス、P2=パケット番号、データは 250 bytes 分割。
    400x600 の 4bit 画像は 120,000 bytes で、30,000 bytes ごとに
    インデックスを進める元の形はそのまま使っている。
  - D4: P1 は bit7=画面検出の有無 (0: 検出する / 1: 検出しない)、
    bit6-0=画面電源投入の遅延 (単位 100ms)。
    仕様書の例は F0 D4 05 80 00 (検出あり、500ms)。
    P2 は bit7=即時リターン、bit6-0=画像インデックス。
  - DE: F0 DE 00 00 01、戻り値 00=完了、01=描画中。

元の epaper_trans_to.py からの主な変更:
  1. D4 の電源投入遅延を 500ms -> 2.0 秒に延ばす実験設定
     (P1=0x14。--refresh-p1 0x05 で仕様書の例に戻せる。
      --no-screen-detect で bit7 を立てた 0x94 も試せる)
  2. 転送完了後、D4 の前に短いウェイトを入れる (既定 0.5 秒)
  3. パケット間に小さな間隔を入れる (既定 10ms、エリア境界 100ms)
  4. D4 の応答から 2 秒後に DE 確認を始め、1 秒間隔で見る。
     描画中の状態と、カードがリセットされる時刻を記録するため。
  5. DE で Card was reset (0x80100068) になったら再接続してから
     確認を続ける。リセット後は同じ接続では何度送っても失敗するため。
  6. 例外や応答を時刻付きで記録し、ステータスワードの意味も出す。
     D4 は自動再送しない (応答がなくても描画が始まっている場合があるため)

v6 で足した実験用オプション:
  - --info-only: 画像を送らず、D1 (設定情報) / D5 (表示中画像) / DE (busy) だけ読む。
    D1 の TLV には圧縮対応の有無、画像容量、電源方式、システム版数が含まれる。
  - --info: 転送前に D1 / D5 を読んで記録する。失敗しても転送は続ける。
  - --refresh-mode wait: D4 の P2 bit7 を 0 にし、busy が戻るまで応答を待つ方式。
    v8 では既定を wait にした。2026-12-30 の実機確認で、D4 応答 16.4 秒、DE data=0 まで成功したため。
  - --no-poll: D4 後は DE を繰り返し送らず、指定秒数だけ場を保ってから最後に1回だけ DE を見る。
    公式 Android サンプルが DE を送らず固定時間待つ形だったため、その比較用。

v7 で足した実験用オプション:
  - --transfer-mode d3-lzo-literal: D3 圧縮転送を、LZO1X のリテラルだけの
    ストリームで試す。圧縮率はほぼ 1 倍なので転送量は減らない。
    目的は、DMN036EW が D3 + LZO1X を受け付けるかを確認すること。
  - --image-index N: D3 の保存先と D4 の表示対象の画像インデックス。
  - --no-refresh: 転送だけして D4 を送らない。表示中の画像を変えずに
    別インデックスへ送る確認用。

使い方:
  python3 epaper_trans_to_v10.py --info-only
  python3 epaper_trans_to_v10.py image1.bmp --refresh-p1 0x05 --no-poll
  python3 epaper_trans_to_v10.py image1.bmp --transfer-mode d3-lzo-literal --image-index 1 --no-refresh
  python3 epaper_trans_to_v10.py --list-readers
"""

import argparse
import time

import numpy as np
from PIL import Image
from smartcard.Exceptions import CardConnectionException
from smartcard.System import readers

WIDTH = 400
HEIGHT = 600

# E Ink Spectra 6 パレット (0:黒, 1:白, 2:黄, 3:赤, 4:青, 5:緑)
SPECTRA6_PALETTE = [
    0, 0, 0,        # Index 0: Black
    255, 255, 255,  # Index 1: White
    255, 255, 0,    # Index 2: Yellow
    255, 0, 0,      # Index 3: Red
    0, 0, 255,      # Index 4: Blue
    0, 255, 0,      # Index 5: Green
]

SPECTRA6_INDEX_TO_RAW = [
    0,  # 0: Black
    1,  # 1: White
    2,  # 2: Yellow
    3,  # 3: Red
    5,  # 4: Blue
    6,  # 5: Green
]

PATTERN_INDEX = {
    "black": 0,
    "white": 1,
    "yellow": 2,
    "red": 3,
    "blue": 4,
    "green": 5,
}

_START = time.monotonic()
_LOG_CALLBACK = None


def log(message):
    line = f"[{time.monotonic() - _START:7.3f}s] {message}"
    print(line, flush=True)
    if _LOG_CALLBACK is not None:
        _LOG_CALLBACK(line)


# FMSC NFC Protocol Appendix A より、関係しそうなものだけ
STATUS_WORDS = {
    (0x90, 0x00): "成功",
    (0x64, 0x54): "画面リフレッシュ失敗",
    (0x64, 0x55): "画面リセット失敗",
    (0x68, 0xC6): "画面リフレッシュのリセット失敗、または画面が存在しない",
    (0x68, 0xCA): "画面リフレッシュ時の低電圧警告",
    (0x68, 0xCB): "画面リフレッシュのタイムアウト警告",
    (0x69, 0x82): "セキュリティ状態が満たされていない (PIN未認証など)",
    (0x69, 0x85): "使用条件が満たされていない",
    (0x69, 0x91): "圧縮アルゴリズムの初期化エラー",
    (0x69, 0x92): "データ解凍失敗",
    (0x69, 0x93): "解凍後のデータ長エラー",
    (0x69, 0x94): "圧縮データ長エラー",
    (0x69, 0x95): "画像パケット番号の不一致",
    (0x69, 0x96): "画像インデックス番号の不一致",
    (0x6A, 0x86): "P1 P2 エラー",
    (0x6A, 0x80): "データフィールドのパラメータエラー",
    (0x67, 0x00): "Lc または Le エラー",
}


def describe_status(sw1, sw2):
    meaning = STATUS_WORDS.get((sw1, sw2), "不明なステータス")
    return f"{sw1:02X} {sw2:02X} ({meaning})"


def _atkinson_dither(img_rgb, palette_rgb):
    """Atkinson（アトキンソン）アルゴリズム"""
    img_np = np.array(img_rgb, dtype=np.float32)
    h, w, _ = img_np.shape
    palette = np.array(palette_rgb, dtype=np.float32)
    output_indices = np.zeros((h, w), dtype=np.uint8)

    for y in range(h):
        for x in range(w):
            old_pixel = img_np[y, x].copy()
            dists = np.sum((palette - old_pixel) ** 2, axis=1)
            idx = np.argmin(dists)
            output_indices[y, x] = idx
            err = (old_pixel - palette[idx]) / 8.0

            if x + 1 < w:
                img_np[y, x + 1] += err
            if x + 2 < w:
                img_np[y, x + 2] += err
            if y + 1 < h and x - 1 >= 0:
                img_np[y + 1, x - 1] += err
            if y + 1 < h:
                img_np[y + 1, x] += err
            if y + 1 < h and x + 1 < w:
                img_np[y + 1, x + 1] += err
            if y + 2 < h:
                img_np[y + 2, x] += err

    res = Image.fromarray(output_indices, mode="P")
    palette_img = Image.new("P", (1, 1))
    palette_img.putpalette(SPECTRA6_PALETTE + [0] * (768 - len(SPECTRA6_PALETTE)))
    res.putpalette(palette_img.getpalette())
    return res


RESAMPLING = {
    "box": Image.Resampling.BOX,
    "lanczos": Image.Resampling.LANCZOS,
    "bilinear": Image.Resampling.BILINEAR,
    "bicubic": Image.Resampling.BICUBIC,
    "nearest": Image.Resampling.NEAREST,
}


def process_image(image_path, method="none", resample="box"):
    palette_img = Image.new("P", (1, 1))
    palette_img.putpalette(SPECTRA6_PALETTE + [0] * (768 - len(SPECTRA6_PALETTE)))

    img = Image.open(image_path).convert("RGB").resize(
        (WIDTH, HEIGHT), RESAMPLING[resample]
    )

    if method == "floyd":
        return img.quantize(palette=palette_img, dither=Image.Dither.FLOYDSTEINBERG)
    if method == "none":
        return img.quantize(palette=palette_img, dither=Image.Dither.NONE)
    if method == "atkinson":
        palette_rgb = [
            SPECTRA6_PALETTE[i : i + 3] for i in range(0, len(SPECTRA6_PALETTE), 3)
        ]
        return _atkinson_dither(img, palette_rgb)
    raise ValueError(f"未対応のディザリング手法です: {method}")


def make_pattern(name):
    img = Image.new("P", (WIDTH, HEIGHT), PATTERN_INDEX[name])
    palette_img = Image.new("P", (1, 1))
    palette_img.putpalette(SPECTRA6_PALETTE + [0] * (768 - len(SPECTRA6_PALETTE)))
    img.putpalette(palette_img.getpalette())
    return img


def pack_to_4bit(quantized_img, rotate180=False):
    if rotate180:
        quantized_img = quantized_img.rotate(180)
    pixels = list(
        quantized_img.get_flattened_data()
        if hasattr(quantized_img, "get_flattened_data")
        else quantized_img.getdata()
    )
    buffer = bytearray()
    for i in range(0, len(pixels), 2):
        index1 = pixels[i]
        index2 = pixels[i + 1] if i + 1 < len(pixels) else 0
        p1 = SPECTRA6_INDEX_TO_RAW[index1]
        p2 = SPECTRA6_INDEX_TO_RAW[index2]
        buffer.append((p1 << 4) | p2)
    return buffer


def _hex(data):
    return " ".join(f"{b:02X}" for b in data)


def _parse_tlv(data):
    items = []
    pos = 0
    while pos + 2 <= len(data):
        tag = data[pos]
        length = data[pos + 1]
        pos += 2
        if pos + length > len(data):
            items.append((tag, data[pos:]))
            break
        items.append((tag, data[pos:pos + length]))
        pos += length
    return items


def log_device_info(connection):
    """D1/D5 を読んで記録する。失敗しても例外を外へ出さない。"""
    try:
        data, sw1, sw2 = connection.transmit([0x00, 0xD1, 0x00, 0x00, 0x00])
        log(f"D1 設定情報: status={describe_status(sw1, sw2)} data={_hex(data)}")
        for tag, value in _parse_tlv(data):
            note = ""
            if tag == 0xB1 and value:
                note = f" (画像容量: {value[0]} 枚分)"
            elif tag == 0xB2 and value:
                note = f" (ユーザーデータ容量: {value[0]} KB)"
            elif tag == 0xB3 and value:
                note = " (電源: 電池)" if value[0] else " (電源: 非接触給電)"
            elif tag == 0xD1 and len(value) >= 2:
                note = (
                    f" (圧縮対応: {'あり' if value[0] else 'なし'}, "
                    f"システム版数: {value[1]})"
                )
            log(f"  D1 TLV tag={tag:02X} len={len(value)} value={_hex(value)}{note}")
    except Exception as e:
        log(f"D1 設定情報の取得に失敗: {type(e).__name__}: {e}")

    try:
        data, sw1, sw2 = connection.transmit([0x00, 0xD5, 0x00, 0x00, 0x00])
        current = data[0] if data else None
        log(
            f"D5 表示中画像インデックス: {current} "
            f"status={describe_status(sw1, sw2)} data={_hex(data)}"
        )
    except Exception as e:
        log(f"D5 表示中画像の取得に失敗: {type(e).__name__}: {e}")


def lzo1x_literal_encode(data):
    """LZO1X のリテラルランだけで data を包む。

    圧縮はしない。D3 が LZO1X を受け付けるかを見るための最小構成で、
    末尾に LZO1X の終端マーカー 17, 0, 0 を付ける。
    """
    n = len(data)
    if n == 0:
        return bytes([17, 0, 0])
    if n < 4:
        raise ValueError("4バイト未満のブロックはこの実験用エンコーダでは扱わない")
    if n <= 238:
        # 先頭バイトが 17 より大きい場合は、その値 - 17 がリテラル長。
        # ただし 18..20 は短い一致として扱われるため、ここでは使わない。
        if n >= 4:
            return bytes([17 + n]) + data + bytes([17, 0, 0])
    if n < 273:
        raise ValueError("239〜272バイトのブロックはこの実験用エンコーダでは扱わない")
    # 一般のリテラルラン: 0 の個数 * 255 + 15 + 最後のバイト + 3 = 長さ
    remaining = n - 18
    zeros = remaining // 255
    last = remaining % 255
    if last == 0:
        zeros -= 1
        last = 255
    return bytes(zeros) + bytes([last]) + data + bytes([17, 0, 0])


def transfer_to_epaper(payload, args):
    available_readers = readers()
    if not available_readers:
        log("エラー: NFCリーダーが見つかりません。")
        return False
    if args.reader_index >= len(available_readers):
        log(f"エラー: reader-index {args.reader_index} は範囲外です。")
        for i, reader in enumerate(available_readers):
            log(f"  [{i}] {reader}")
        return False

    reader = available_readers[args.reader_index]
    log(f"接続端末: [{args.reader_index}] {reader}")
    connection = reader.createConnection()
    connection.connect()
    log("接続しました。名札を動かさないでください。")
    try:
        log(f"ATR: {_hex(connection.getATR())}")
    except Exception:
        pass

    if args.info or args.info_only:
        log_device_info(connection)
    if args.info_only:
        try:
            data, sw1, sw2 = connection.transmit([0xF0, 0xDE, 0x00, 0x00, 0x01])
            state = data[0] if data else None
            log(f"DE busy状態: data={state} status={describe_status(sw1, sw2)}")
        except Exception as e:
            log(f"DE busy状態の取得に失敗: {type(e).__name__}: {e}")
        return True

    if args.connect_wait > 0:
        log(f"接続後の蓄電ウェイト {args.connect_wait:.2f} 秒")
        time.sleep(args.connect_wait)

    chunk_size = 250
    total_chunks = (len(payload) + chunk_size - 1) // chunk_size
    log(f"転送開始 (全 {total_chunks} パケット、{len(payload)} bytes)")

    # 1. 画像データの分割書き込み (D2 / D3 コマンド)
    if args.transfer_mode == "d3-lzo-literal":
        blocks = [
            payload[i:i + 2000] for i in range(0, len(payload), 2000)
        ]
        total_packets = 0
        for block_idx, block in enumerate(blocks):
            compressed = lzo1x_literal_encode(bytes(block))
            sub_packets = [
                compressed[i:i + 250]
                for i in range(0, len(compressed), 250)
            ]
            for sub_idx, sub in enumerate(sub_packets):
                is_last = (
                    block_idx == len(blocks) - 1
                    and sub_idx == len(sub_packets) - 1
                )
                data_field = [block_idx & 0xFF, sub_idx & 0xFF] + list(sub)
                d3_cmd = [
                    0xF0, 0xD3, args.image_index & 0xFF,
                    0x01 if is_last else 0x00, len(data_field),
                ] + data_field
                try:
                    _data, sw1, sw2 = connection.transmit(d3_cmd)
                except CardConnectionException as e:
                    log(
                        f"D3 通信エラー: block {block_idx} sub {sub_idx} で "
                        f"{type(e).__name__}: {e}"
                    )
                    return False
                if (sw1, sw2) != (0x90, 0x00):
                    log(
                        f"D3 送信拒否: block {block_idx} sub {sub_idx} "
                        f"({describe_status(sw1, sw2)})"
                    )
                    return False
                total_packets += 1
                if args.packet_delay_ms > 0:
                    time.sleep(args.packet_delay_ms / 1000.0)
            if (block_idx + 1) % 10 == 0 or block_idx + 1 == len(blocks):
                log(
                    f"D3 進捗: block {block_idx + 1}/{len(blocks)} "
                    f"({total_packets} パケット)"
                )
        log(
            f"D3 全パケット送信完了: {total_packets} パケット、"
            f"画像インデックス {args.image_index}"
        )
        if args.no_refresh:
            log("--no-refresh のため D4 は送りません。表示は変わりません。")
            return True
    else:
      for packet_idx in range(total_chunks):
        chunk = payload[packet_idx * chunk_size : (packet_idx + 1) * chunk_size]
        p1 = packet_idx // 120  # Image Index (area)
        p2 = packet_idx % 120   # Sequence Number
        d2_cmd = [0xF0, 0xD2, p1 & 0xFF, p2 & 0xFF, len(chunk)] + list(chunk)

        try:
            _data, sw1, sw2 = connection.transmit(d2_cmd)
        except CardConnectionException as e:
            log(f"通信エラー: パケット {packet_idx} で {type(e).__name__}: {e}")
            return False
        if (sw1, sw2) != (0x90, 0x00):
            log(
                f"エラー: パケット {packet_idx} 送信拒否 "
                f"({describe_status(sw1, sw2)})"
            )
            return False

        if packet_idx + 1 < total_chunks:
            next_area = (packet_idx + 1) // 120
            if next_area != p1:
                if args.area_delay_ms > 0:
                    time.sleep(args.area_delay_ms / 1000.0)
            elif args.packet_delay_ms > 0:
                time.sleep(args.packet_delay_ms / 1000.0)

        if (packet_idx + 1) % 120 == 0 or packet_idx + 1 == total_chunks:
            log(f"進捗: {packet_idx + 1}/{total_chunks} パケット (area {p1} 完了)")

    log("全画像パケット送信完了。")

    # 2. リフレッシュ前の蓄電ウェイト
    #    転送で使った分を、場を保ったまま少し戻してから描画を始める。
    if args.pre_refresh_wait > 0:
        log(f"リフレッシュ前の蓄電ウェイト {args.pre_refresh_wait:.2f} 秒")
        time.sleep(args.pre_refresh_wait)

    # 3. 画面リフレッシュ指示 (D4 コマンド)
    #    P1 bit7: 画面検出 (0: 検出する / 1: 検出しない)
    #    P1 bit6-0: 画面電源投入の遅延 (単位 100ms、0 は外部電池)
    #    仕様書の表記には一部あいまいさがあるが、bit7=0 の範囲
    #    (既定の 0x14 など) では遅延の読み取りは変わらない。
    #    P2 bit7: 即時リターン、bit6-0: 画像インデックス
    #    仕様書の例は F0 D4 05 80 00 (検出あり、500ms、即時リターン)。
    if args.refresh_p1 is not None:
        refresh_p1 = args.refresh_p1 & 0xFF
    else:
        delay_units = round(args.refresh_delay_ms / 100)
        delay_units = max(0, min(0x7F, delay_units))
        refresh_p1 = delay_units | (0x80 if args.no_screen_detect else 0x00)
    detect_text = "検出しない" if refresh_p1 & 0x80 else "検出する"
    delay_ms = (refresh_p1 & 0x7F) * 100
    refresh_p2 = (0x00 if args.refresh_mode == "wait" else 0x80) | (
        args.image_index & 0x7F
    )
    d4_cmd = [0xF0, 0xD4, refresh_p1, refresh_p2, 0x00]
    log(
        f"画面リフレッシュ指示を送信: {' '.join(f'{b:02X}' for b in d4_cmd)} "
        f"(画面検出: {detect_text}、電源投入遅延: {delay_ms}ms、"
        f"応答方式: {args.refresh_mode})"
    )
    d4_started = time.monotonic()
    try:
        _data, sw1, sw2 = connection.transmit(d4_cmd)
        log(
            f"D4 応答: {describe_status(sw1, sw2)} "
            f"({(time.monotonic() - d4_started) * 1000:.0f}ms)"
        )
        if (sw1, sw2) != (0x90, 0x00):
            log("描画指示が拒否されました。画面表示を確認してください。")
            return False
    except Exception as e:
        # 応答がなくても描画が始まっている場合があるため、D4 は再送せず
        # そのまま完了確認へ進む。
        log(
            f"D4 送信時の通信エラー ({(time.monotonic() - d4_started) * 1000:.0f}ms): "
            f"{type(e).__name__}: {e}"
        )
        log("D4 は再送しません。描画が始まっている可能性があるため確認を続けます。")

    # 4. 描画中の完了確認 (DE コマンド)
    #    wait 方式では D4 応答自体が busy 終了を意味するはずなので、
    #    最後に DE を1回だけ見て記録する。
    #    no-poll では公式サンプルに寄せ、固定時間待ってから DE を1回だけ見る。
    if args.refresh_mode == "wait" or args.no_poll:
        if args.no_poll and args.refresh_mode != "wait":
            log(
                f"DE を送らず {args.refresh_wait_seconds:.1f} 秒、"
                "名札を動かさず給電を維持します。"
            )
            time.sleep(args.refresh_wait_seconds)
        try:
            data, sw1, sw2 = connection.transmit([0xF0, 0xDE, 0x00, 0x00, 0x01])
            state = data[0] if data else None
            log(f"DE 最終確認: data={state} status={describe_status(sw1, sw2)}")
            return (sw1, sw2) == (0x90, 0x00) and state == 0x00
        except Exception as e:
            log(f"DE 最終確認で通信エラー: {type(e).__name__}: {e}")
            log("画面表示を確認してください。")
            return False

    #    早めに確認を始め、busy が返るか、カードがリセットされるかを見る。
    if args.poll_delay > 0:
        log(f"描画中です。{args.poll_delay:.1f} 秒は問い合わせず給電を維持します。")
        time.sleep(args.poll_delay)

    de_cmd = [0xF0, 0xDE, 0x00, 0x00, 0x01]
    deadline = time.monotonic() + args.timeout
    poll_count = 0
    error_count = 0
    while time.monotonic() < deadline:
        poll_count += 1
        try:
            data, sw1, sw2 = connection.transmit(de_cmd)
            state = data[0] if data else None
            log(
                f"DE 確認 {poll_count}: data={state} "
                f"status={describe_status(sw1, sw2)}"
            )
            if (sw1, sw2) == (0x90, 0x00) and state == 0x00:
                log("【完了】画面の描画が正常に完了しました。")
                return True
        except Exception as e:
            error_count += 1
            log(
                f"DE 確認 {poll_count}: 通信エラー {error_count} 回目 "
                f"{type(e).__name__}: {e}"
            )
            # Card was reset のあとは、同じ接続では送信できない。
            # 再接続してから次の DE 確認へ進む。
            time.sleep(0.5)
            try:
                connection.reconnect()
                log("再接続しました。")
            except Exception as reconnect_error:
                log(
                    "再接続に失敗しました: "
                    f"{type(reconnect_error).__name__}: {reconnect_error}"
                )
                try:
                    connection.disconnect()
                except Exception:
                    pass
                try:
                    connection = reader.createConnection()
                    connection.connect()
                    log("新しい接続を作り直しました。")
                except Exception as connect_error:
                    log(
                        "新しい接続にも失敗しました: "
                        f"{type(connect_error).__name__}: {connect_error}"
                    )
        time.sleep(args.poll_interval)

    log("描画タイムアウト。画面表示を確認してください。")
    return False


def run_gui(args):
    """Tcl/Tk (tkinter) の簡易GUI。プレビューを見てから書き込む。"""
    global _LOG_CALLBACK
    import copy
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from PIL import ImageTk

    root = tk.Tk()
    root.title("DMN036EW 名札書き込み")
    root.minsize(760, 640)

    state = {"path": None, "busy": False, "photos": []}
    log_queue = queue.Queue()
    _LOG_CALLBACK = log_queue.put

    top = ttk.Frame(root, padding=10)
    top.pack(fill="x")
    path_var = tk.StringVar(value="画像を選んでください")
    ttk.Label(top, textvariable=path_var).pack(side="left", fill="x", expand=True)

    method_var = tk.StringVar(value="atkinson")
    resample_var = tk.StringVar(value="lanczos")
    rotate_var = tk.BooleanVar(value=True)

    preview_frame = ttk.Frame(root, padding=(10, 0, 10, 10))
    preview_frame.pack(fill="both", expand=True)
    original_label = ttk.Label(preview_frame, text="元画像", anchor="center")
    original_label.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
    preview_label = ttk.Label(preview_frame, text="減色プレビュー", anchor="center")
    preview_label.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
    preview_frame.columnconfigure(0, weight=1)
    preview_frame.columnconfigure(1, weight=1)
    preview_frame.rowconfigure(0, weight=1)

    controls = ttk.Frame(root, padding=(10, 0, 10, 10))
    controls.pack(fill="x")
    ttk.Label(controls, text="ディザ:").pack(side="left")
    for value, label in [("none", "なし"), ("floyd", "Floyd"), ("atkinson", "Atkinson")]:
        ttk.Radiobutton(
            controls, text=label, value=value, variable=method_var,
            command=lambda: update_preview(),
        ).pack(side="left", padx=(4, 0))
    ttk.Label(controls, text="リサイズ:").pack(side="left", padx=(14, 4))
    resample_box = ttk.Combobox(
        controls, textvariable=resample_var, values=sorted(RESAMPLING),
        state="readonly", width=10,
    )
    resample_box.pack(side="left")
    resample_box.bind("<<ComboboxSelected>>", lambda _event: update_preview())
    ttk.Checkbutton(
        controls, text="書き込み時に180度回転", variable=rotate_var,
    ).pack(side="left", padx=(14, 0))

    log_text = tk.Text(root, height=10, wrap="word")
    log_text.pack(fill="x", padx=10, pady=(0, 10))
    log_text.configure(state="disabled")

    buttons = ttk.Frame(root, padding=(10, 0, 10, 10))
    buttons.pack(fill="x")

    def append_log(line):
        log_text.configure(state="normal")
        log_text.insert("end", line + "\n")
        log_text.see("end")
        log_text.configure(state="disabled")

    def drain_log():
        while True:
            try:
                append_log(log_queue.get_nowait())
            except queue.Empty:
                break
        root.after(100, drain_log)

    def fit_photo(image):
        shown = image.copy()
        shown.thumbnail((340, 510), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(shown)

    def update_preview():
        if not state["path"]:
            return
        try:
            with Image.open(state["path"]) as source:
                original = source.convert("RGB")
            preview = process_image(
                state["path"], method=method_var.get(),
                resample=resample_var.get(),
            )
        except Exception as e:
            messagebox.showerror("画像を開けません", f"{type(e).__name__}: {e}")
            return
        state["photos"] = [fit_photo(original), fit_photo(preview)]
        original_label.configure(image=state["photos"][0], text="")
        preview_label.configure(image=state["photos"][1], text="")
        log(
            f"プレビュー更新: {state['path']} "
            f"(method={method_var.get()}, resample={resample_var.get()})"
        )

    def choose_image():
        path = filedialog.askopenfilename(
            title="名札に表示する画像を選ぶ",
            filetypes=[
                ("画像", "*.png *.jpg *.jpeg *.bmp *.gif *.webp"),
                ("すべてのファイル", "*.*"),
            ],
        )
        if path:
            state["path"] = path
            path_var.set(path)
            update_preview()

    def set_busy(busy):
        state["busy"] = busy
        write_button.configure(state="disabled" if busy else "normal")
        info_button.configure(state="disabled" if busy else "normal")
        choose_button.configure(state="disabled" if busy else "normal")

    def run_task(task_args, payload):
        def worker():
            try:
                ok = transfer_to_epaper(payload, task_args)
                log("完了しました。" if ok else "失敗しました。ログを確認してください。")
            except Exception as e:
                log(f"エラー: {type(e).__name__}: {e}")
            finally:
                root.after(0, lambda: set_busy(False))

        set_busy(True)
        threading.Thread(target=worker, daemon=True).start()

    def write_image():
        if state["busy"]:
            return
        if not state["path"]:
            messagebox.showinfo("画像が未選択", "先に画像を選んでください。")
            return
        try:
            preview = process_image(
                state["path"], method=method_var.get(),
                resample=resample_var.get(),
            )
            payload = pack_to_4bit(preview, rotate180=rotate_var.get())
        except Exception as e:
            messagebox.showerror("画像処理に失敗", f"{type(e).__name__}: {e}")
            return
        task_args = copy.copy(args)
        task_args.image = state["path"]
        task_args.method = method_var.get()
        task_args.resample = resample_var.get()
        task_args.info_only = False
        task_args.pattern = None
        task_args.refresh_mode = "wait"
        log(f"書き込み開始: {state['path']}")
        run_task(task_args, payload)

    def read_info():
        if state["busy"]:
            return
        task_args = copy.copy(args)
        task_args.info_only = True
        run_task(task_args, bytearray())

    choose_button = ttk.Button(top, text="画像を選ぶ", command=choose_image)
    choose_button.pack(side="right", padx=(10, 0))
    write_button = ttk.Button(buttons, text="名札へ書き込む", command=write_image)
    write_button.pack(side="left")
    info_button = ttk.Button(buttons, text="設定だけ読む", command=read_info)
    info_button.pack(side="left", padx=(8, 0))
    ttk.Label(
        buttons,
        text="書き込み中は名札をリーダーから動かさないでください。",
    ).pack(side="left", padx=(14, 0))

    if args.image and args.image != "image1.bmp":
        state["path"] = args.image
        path_var.set(args.image)
        update_preview()

    drain_log()
    root.mainloop()
    return True


def parse_args():
    parser = argparse.ArgumentParser(
        description="Good Display DMN036EW へ NFC で画像を書き込む"
    )
    parser.add_argument("image", nargs="?", default="image1.bmp",
                        help="送信したい画像ファイル (既定: image1.bmp)")
    parser.add_argument("--method", choices=["none", "floyd", "atkinson"],
                        default="none", help="ディザリング手法 (既定: none)")
    parser.add_argument("--resample", choices=sorted(RESAMPLING),
                        default="box", help="リサイズ手法 (既定: box)")
    parser.add_argument("--pattern", choices=sorted(PATTERN_INDEX),
                        help="画像の代わりに単色パターンを送る (切り分け用)")
    parser.add_argument("--refresh-p1", type=lambda s: int(s, 0), default=None,
                        help="D4 の P1 を直接指定 (例: 0x05 は仕様書の例、"
                             "0x85 は検出なし+500ms)。指定時は下の2つより優先")
    parser.add_argument("--refresh-delay-ms", type=float, default=500,
                        help="D4 の画面電源投入遅延 ms、100ms単位 (既定: 500)")
    parser.add_argument("--no-screen-detect", action="store_true",
                        help="D4 の P1 bit7 を立て、画面検出をしない")
    parser.add_argument("--connect-wait", type=float, default=0.5,
                        help="接続後の蓄電ウェイト秒 (既定: 0.5)")
    parser.add_argument("--packet-delay-ms", type=float, default=10,
                        help="パケット間の間隔 ms (既定: 10)")
    parser.add_argument("--area-delay-ms", type=float, default=100,
                        help="エリア境界の間隔 ms (既定: 100)")
    parser.add_argument("--pre-refresh-wait", type=float, default=0.5,
                        help="D4 前の蓄電ウェイト秒 (既定: 0.5)")
    parser.add_argument("--poll-delay", type=float, default=2.0,
                        help="D4 応答後、最初の DE 確認までの秒 (既定: 2)")
    parser.add_argument("--poll-interval", type=float, default=1.0,
                        help="DE 確認の間隔秒 (既定: 1.0)")
    parser.add_argument("--timeout", type=float, default=35.0,
                        help="DE 確認を始めてからのタイムアウト秒 (既定: 35)")
    parser.add_argument("--reader-index", type=int, default=0,
                        help="使うリーダーの番号 (既定: 0)")
    parser.add_argument("--list-readers", action="store_true",
                        help="リーダー一覧だけ表示して終了")
    parser.add_argument("--info", action="store_true",
                        help="転送前に D1 設定情報と D5 表示中画像を読む")
    parser.add_argument("--info-only", action="store_true",
                        help="画像を送らず D1 / D5 / DE だけ読んで終了")
    parser.add_argument("--refresh-mode", choices=["immediate", "wait"],
                        default="wait",
                        help="D4 の応答方式 (既定: wait)")
    parser.add_argument("--no-poll", action="store_true",
                        help="D4 後は DE を繰り返さず固定時間待ってから1回だけ見る")
    parser.add_argument("--refresh-wait-seconds", type=float, default=20.0,
                        help="--no-poll で待つ秒数 (既定: 20)")
    parser.add_argument("--transfer-mode", choices=["d2", "d3-lzo-literal"],
                        default="d2",
                        help="転送方式 (既定: d2)")
    parser.add_argument("--image-index", type=int, default=0,
                        help="D3 の保存先と D4 の表示対象 (既定: 0)")
    parser.add_argument("--no-refresh", action="store_true",
                        help="転送だけして D4 を送らない")
    parser.add_argument("--gui", action="store_true",
                        help="Tcl/Tk GUIを開く")
    parser.add_argument("--rotate-180", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="書き込みデータを180度回転する (既定: 有効)")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    if args.gui:
        raise SystemExit(0 if run_gui(args) else 1)

    if args.list_readers:
        for i, reader in enumerate(readers()):
            print(f"[{i}] {reader}")
        raise SystemExit(0)

    if args.info_only:
        bin_data = bytearray()
    elif args.pattern:
        q_img = make_pattern(args.pattern)
        log(f"単色パターン: {args.pattern}")
        bin_data = pack_to_4bit(q_img)
    else:
        q_img = process_image(args.image, method=args.method,
                              resample=args.resample)
        log(f"画像: {args.image} (method={args.method}, "
            f"resample={args.resample})")
        bin_data = pack_to_4bit(q_img, rotate180=args.rotate_180)
    ok = transfer_to_epaper(bin_data, args)
    raise SystemExit(0 if ok else 1)
