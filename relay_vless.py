# relay_vless.py
# بخش VLESS Relay — جدا شده از main.py (منطق اصلی دست‌نخورده)
# تغییر: ثبت IP واقعی کلاینت (با احتساب هدر x-forwarded-for پشت پراکسی) در connections

import asyncio
import secrets
import time
from datetime import datetime

from fastapi import WebSocket, WebSocketDisconnect

from main import (
    LINKS,
    LINKS_LOCK,
    stats,
    hourly_traffic,
    connections,
    error_logs,
    logger,
    is_link_allowed,
    is_ip_allowed,
    save_link_usage,
    redis_save_link,
    redis_save_link_guarded,
    log_activity,
    now_ir,
    refresh_links_and_subs,
)

# ══════════════════════════════════════════════════════════════════════════════
# VLESS Relay — بهینه‌شده برای حداکثر throughput
# ══════════════════════════════════════════════════════════════════════════════

RELAY_BUF = 256 * 1024   # 256 KB buffer

# هر چند وقت یک‌بار مصرفِ در حال رشدِ یک لینک، در میانه‌ی یک اتصال زنده (نه فقط
# در پایانش)، بی سر و صدا و نقطه‌ای (تک‌فیلد) در Redis نوشته بشه. قبلاً این کار
# اصلاً در طول یک اتصال زنده انجام نمی‌شد (فقط انتهای تونل)، پس roomً مصرفِ یک
# دانلود طولانی، هم بین instanceهای دیگر دیده نمی‌شد و هم اگر instance کرش/ری‌استارت
# می‌کرد، کامل گم می‌شد.
PERSIST_INTERVAL = 5.0  # ثانیه
_last_persist: dict = {}

def _ws_client_ip(ws: WebSocket) -> str:
    fwd = ws.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    real_ip = ws.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    return ws.client.host if ws.client else "نامشخص"

async def parse_vless_header(chunk: bytes):
    if len(chunk) < 24:
        raise ValueError("chunk too small")
    pos = 1
    pos += 16
    addon_len = chunk[pos]; pos += 1 + addon_len
    command = chunk[pos]; pos += 1
    port = int.from_bytes(chunk[pos:pos+2], "big"); pos += 2
    addr_type = chunk[pos]; pos += 1
    if addr_type == 1:
        address = ".".join(str(b) for b in chunk[pos:pos+4]); pos += 4
    elif addr_type == 2:
        dlen = chunk[pos]; pos += 1
        address = chunk[pos:pos+dlen].decode("utf-8", errors="ignore"); pos += dlen
    elif addr_type == 3:
        ab = chunk[pos:pos+16]; pos += 16
        address = ":".join(f"{ab[i]:02x}{ab[i+1]:02x}" for i in range(0, 16, 2))
    else:
        raise ValueError(f"unknown addr type: {addr_type}")
    return command, address, port, chunk[pos:]

async def check_and_use(uid: str, n: int) -> bool:
    quota_hit = False
    async with LINKS_LOCK:
        link = LINKS.get(uid)
        if link is None:
            return False
        if not is_link_allowed(link):
            return False
        link["used_bytes"] += n
        stats["total_bytes"] += n
        hourly_traffic[now_ir().strftime("%H:00")] += n
        # وقتی همین چانک باعث رسیدن مصرف به سقف حجم می‌شود، خود کانفیگ هم به‌صورت
        # خودکار «غیرفعال» می‌شود (نه فقط اینکه is_link_allowed در چانک بعدی رد
        # کند). این‌طوری هم پنل هم ربات تلگرام بلافاصله وضعیت واقعی («غیرفعال») را
        # نشان می‌دهند، نه یک کانفیگ که هنوز «فعال 🟢» نمایش داده می‌شود ولی در
        # عمل مسدود است.
        lb = link.get("limit_bytes", 0)
        if lb > 0 and link["used_bytes"] >= lb and link.get("active", True):
            link["active"] = False
            quota_hit = True
        snapshot = dict(link)

    # پایداری تناوبی: هر PERSIST_INTERVAL ثانیه یک‌بار برای هر uid، فقط همان یک
    # فیلد (نه کل LINKS) در Redis نوشته می‌شود — نه بیشتر (تا فشار روی Redis
    # زیاد نشود) و نه فقط در پایان اتصال (تا مصرفِ اتصال‌های طولانی هم زودتر دیده
    # شود و در صورت کرش کردن instance کمتر از دست برود).
    now = time.monotonic()
    if quota_hit:
        # لحظه‌ی اتمام حجم فوری (بدون تاخیرِ PERSIST_INTERVAL معمول) ذخیره می‌شود
        # تا هم پنل/ربات بلافاصله «غیرفعال» را نشان دهند و هم سایر instance ها
        # بلافاصله جلوی مصرف بیشتر از همین کانفیگ را بگیرند.
        _last_persist[uid] = now
        asyncio.create_task(redis_save_link_guarded(uid, snapshot))
        log_activity("link", f"کانفیگ «{snapshot.get('label')}» به‌دلیل اتمام حجم به‌صورت خودکار غیرفعال شد", "warn")
    elif now - _last_persist.get(uid, 0.0) >= PERSIST_INTERVAL:
        _last_persist[uid] = now
        asyncio.create_task(redis_save_link_guarded(uid, snapshot))
    return True

async def relay_ws_to_tcp(ws: WebSocket, writer: asyncio.StreamWriter, conn_id: str, uid: str):
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            data = msg.get("bytes") or (msg.get("text") or "").encode()
            if not data:
                continue
            if not await check_and_use(uid, len(data)):
                await ws.close(code=1008, reason="quota/disabled/unknown")
                break
            stats["total_requests"] += 1
            connections[conn_id]["bytes"] += len(data)
            writer.write(data)
            if writer.transport.get_write_buffer_size() > RELAY_BUF:
                await writer.drain()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        try:
            writer.write_eof()
        except Exception:
            pass

async def relay_tcp_to_ws(ws: WebSocket, reader: asyncio.StreamReader, conn_id: str, uid: str):
    first = True
    try:
        while True:
            data = await reader.read(RELAY_BUF)
            if not data:
                break
            if not await check_and_use(uid, len(data)):
                await ws.close(code=1008, reason="quota/disabled/unknown")
                break
            connections[conn_id]["bytes"] += len(data)
            payload = (b"\x00\x00" + data) if first else data
            first = False
            await ws.send_bytes(payload)
    except Exception:
        pass

async def websocket_tunnel(ws: WebSocket, uuid: str):
    await ws.accept()

    # این‌جا داریم تصمیم می‌گیریم یک اتصال کاملاً جدید رو قبول کنیم یا نه، پس
    # همیشه fresh چک می‌کنیم (نه throttle‌شده) — تا اگه کوتای این لینک همین الان
    # روی یک instance/worker دیگه تمام شده بود، همین‌جا هم بلافاصله دیده بشه؛
    # وگرنه یک اتصال جدید که به یک instance عقب‌افتاده بخوره می‌تونست رد بشه.
    await refresh_links_and_subs(force=True)
    async with LINKS_LOCK:
        link = LINKS.get(uuid)

    if not is_link_allowed(link):
        logger.warning(f"🚫 WS rejected uuid={uuid[:8]}… (not allowed)")
        await ws.close(code=1008, reason="not authorized")
        return

    ip = _ws_client_ip(ws)

    if not is_ip_allowed(link, uuid, ip):
        logger.warning(f"🚫 WS rejected uuid={uuid[:8]}… ip={ip} (ip limit reached)")
        log_activity("connection", f"اتصال {ip} به کانفیگ «{link.get('label','?')}» رد شد (محدودیت تعداد آی‌پی)", "warn")
        await ws.close(code=1008, reason="ip limit reached")
        return

    conn_id = secrets.token_urlsafe(6)
    connections[conn_id] = {
        "uuid": uuid,
        "ip": ip,
        "transport": "vless-ws",
        "connected_at": datetime.now().isoformat(),
        "bytes": 0,
    }
    logger.info(f"✅ WS [{conn_id}] uuid={uuid[:8]}… ip={ip} total={len(connections)}")
    log_activity("connection", f"اتصال جدید از {ip} (کانفیگ {link.get('label','?')})", "info")
    writer = None

    try:
        first_msg = await asyncio.wait_for(ws.receive(), timeout=15.0)
        if first_msg["type"] == "websocket.disconnect":
            return
        first_chunk = first_msg.get("bytes") or (first_msg.get("text") or "").encode()
        if not first_chunk:
            return

        command, address, port, payload = await parse_vless_header(first_chunk)

        if not await check_and_use(uuid, len(first_chunk)):
            await ws.close(code=1008, reason="quota/disabled")
            return

        stats["total_requests"] += 1
        connections[conn_id]["bytes"] += len(first_chunk)
        logger.info(f"➡️  [{conn_id}] → {address}:{port}")

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(address, port),
            timeout=10.0
        )
        sock = writer.transport.get_extra_info('socket')
        if sock:
            import socket
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        if payload:
            writer.write(payload)
            await writer.drain()

        done, pending = await asyncio.wait(
            {
                asyncio.create_task(relay_ws_to_tcp(ws, writer, conn_id, uuid)),
                asyncio.create_task(relay_tcp_to_ws(ws, reader, conn_id, uuid)),
            },
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        # فقط همین یک لینک را نهایی سیو کن — نه save_state() که کل LINKS محلی
        # (که ممکن است شامل کانفیگ‌های حذف‌شده‌ی توسط instance دیگری باشد، اگر
        # این instance مدتی رفرش نشده باشد) را با HSET کامل روی Redis می‌نوشت.
        # سیوِ نهایی خودش پایین‌تر در finally انجام می‌شه (تا مسیرهای خطا/قطع
        # ناگهانی رو هم پوشش بده)، نه این‌جا.

    except WebSocketDisconnect:
        pass
    except asyncio.TimeoutError:
        stats["total_errors"] += 1
        error_logs.append({"error": "connection timeout", "time": datetime.now().isoformat()})
    except Exception as exc:
        stats["total_errors"] += 1
        error_logs.append({"error": str(exc), "time": datetime.now().isoformat()})
        logger.error(f"WS error [{conn_id}]: {exc}")
    finally:
        if writer:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        # عمداً await شده (نه create_task/fire-and-forget) و در finally (نه فقط
        # مسیر موفق): روی محیط‌های serverless (مثل Vercel) ممکنه instance درست
        # بعد از برگشتِ handler فریز/کشته بشه، و یک تسک پس‌زمینه‌ی تمام‌نشده
        # هیچ‌وقت به Redis نرسه — دقیقاً همون چیزی که باعث می‌شد چند ثانیه بعد
        # از قطع (روی یک cold start جدید که از Redis می‌خونه) حجم مصرفی به
        # نسخه‌ی قدیمی‌تر برگرده. اینجا چون در finally هست، مسیرهای خطا/قطع
        # ناگهانی رو هم پوشش می‌ده.
        await save_link_usage(uuid)
        connections.pop(conn_id, None)
        logger.info(f"🔌 WS closed [{conn_id}] total={len(connections)}")
