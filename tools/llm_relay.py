#!/usr/bin/env python3
"""Тупой TCP-релей :8082 -> 192.168.51.105:8081 (эмулятор потерял маршрут в LAN)."""
import socket
import sys
import threading

SRC = ("0.0.0.0", int(sys.argv[1]) if len(sys.argv) > 1 else 8082)
DST = (sys.argv[2] if len(sys.argv) > 2 else "192.168.51.105",
       int(sys.argv[3]) if len(sys.argv) > 3 else 8081)


def pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(c: socket.socket) -> None:
    try:
        up = socket.create_connection(DST, timeout=30)
    except OSError:
        c.close()
        return
    t1 = threading.Thread(target=pipe, args=(c, up), daemon=True)
    t2 = threading.Thread(target=pipe, args=(up, c), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    c.close()
    up.close()


with socket.socket() as s:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(SRC)
    s.listen(16)
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()
