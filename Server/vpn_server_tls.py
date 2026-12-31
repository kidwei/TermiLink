import socket
import struct
import subprocess
import threading
import os
import ssl
import time
import json

from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import uvicorn

# Get the absolute path of the script directory
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Try to load environment variables from .env file
def load_env():
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip()
                    # Strip quotes
                    value = value.strip('"\'')
                    os.environ[key] = value

# Read VALID_TOKENS from environment variable, format: token1,token2
def load_valid_tokens():
    # Try to load .env file first
    load_env()
    tokens_str = os.getenv("VALID_TOKENS", "")
    if not tokens_str:
        # If environment variable is not set, use default value
        return {"my_secure_token_123456"}
    # Split by comma and strip whitespace
    tokens = [t.strip() for t in tokens_str.split(",")]
    return set(tokens)

# Read ADMIN_TOKEN from environment variable, used to protect the control API
def load_admin_token():
    # load_valid_tokens() already loaded the .env file
    token = os.getenv("ADMIN_TOKEN", "")
    if not token:
        # If environment variable is not set, use default value
        return "my_admin_token_123456"
    return token.strip()

# Load environment variables and get valid tokens
VALID_TOKENS = load_valid_tokens()
# Admin token that protects the control API endpoints
ADMIN_TOKEN = load_admin_token()

# Global list: stores all connected client TLS sockets
connected_clients = []
clients_lock = threading.Lock()

TUN_DEVICE = "/dev/net/tun"
TUN_NAME = "tun0"
TUNSETIFF = 0x400454CA
IFF_TUN = 0x0001
IFF_NO_PI = 0x1000
IFNAMSIZ = 16
# Linux 上 struct ifreq 固定 40 字节：16 字节接口名 + 24 字节 union。
IFREQ_SIZE = 40

# 单条连接的 TLS 握手超时（秒）。超过这个时间仍未完成握手的连接会被丢弃，
# 防止“只建 TCP 不发 ClientHello”的僵尸连接拖死服务。
HANDSHAKE_TIMEOUT = 10.0
# 同时进行握手的连接上限。
MAX_PENDING_HANDSHAKES = 32


def create_tun_fd():
    """打开 /dev/net/tun 并 attach 到 tun0，返回 fd（调用方负责关闭）。"""
    import fcntl
    import array

    fd = os.open(TUN_DEVICE, os.O_RDWR)
    try:
        # 缓冲区必须给满 40 字节。内核 TUNSETIFF 会按完整 struct ifreq
        # 做 copy_from_user / copy_to_user，长度不足会越界读写 Python 堆，
        # 表现为随机失败甚至进程内存被破坏。
        ifr = array.array(
            "B",
            TUN_NAME.encode().ljust(IFNAMSIZ, b"\x00")
            + struct.pack("H", IFF_TUN | IFF_NO_PI)
            + b"\x00" * (IFREQ_SIZE - IFNAMSIZ - 2),
        )
        fcntl.ioctl(fd, TUNSETIFF, ifr)
        return fd
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        raise


def run_ip(args):
    """尽力执行 ip 命令，用于清理残留接口状态。"""
    import subprocess

    try:
        subprocess.run(["ip"] + args, capture_output=True, timeout=5)
    except Exception:
        pass


class VPNServer:
    """Manages the lifecycle of the TLS VPN service so it can be
    started/stopped on demand via the FastAPI control endpoints."""

    def __init__(self, host="0.0.0.0", port=10012):
        self.host = host
        self.port = port
        self.running = False
        self.tun_fd = None
        self.listener = None
        self.tun_thread = None
        self.accept_thread = None
        self._lock = threading.Lock()
        # 限制同时进行 TLS 握手的连接数，避免扫描器狂刷建连时线程无限膨胀。
        self._client_slots = threading.Semaphore(MAX_PENDING_HANDSHAKES)

    def is_running(self):
        return self.running

    def start(self):
        """Start the VPN service. Returns (success, message)."""
        with self._lock:
            if self.running:
                return False, "VPN service is already running"

            # Create TUN virtual network interface
            # Note: root privileges required to run on Linux
            try:
                tun_fd = create_tun_fd()
            except Exception as e:
                # 进程异常退出时可能残留同名 TUN 设备，导致 TUNSETIFF 返回
                # EBUSY。先清理残留接口再重试一次。
                print(f"[-] First TUN create attempt failed: {e}, cleaning up and retrying")
                run_ip(["link", "delete", TUN_NAME])
                try:
                    tun_fd = create_tun_fd()
                except Exception as retry_error:
                    msg = f"Failed to create TUN interface: {retry_error}"
                    print(f"[-] {msg} (requires root privileges)")
                    return False, msg
            print("[+] TUN interface tun0 created successfully")

            # Configure tun0: assign the gateway IP and bring the link up.
            # TUNSETIFF creates a non-persistent device with no address and in
            # DOWN state. Without this there is no route back to the clients
            # (192.168.50.0/24) and the kernel drops everything on a DOWN
            # interface — the tunnel previously only worked when install.sh
            # happened to have pre-configured a persistent tun0, and broke
            # after every stop/start cycle destroyed that device.
            try:
                subprocess.run(
                    ["ip", "addr", "replace", "192.168.50.1/24", "dev", "tun0"],
                    check=True, capture_output=True,
                )
                subprocess.run(
                    ["ip", "link", "set", "dev", "tun0", "up"],
                    check=True, capture_output=True,
                )
                print("[+] tun0 configured: 192.168.50.1/24, state UP")
            except Exception as e:
                os.close(tun_fd)
                msg = f"Failed to configure tun0: {e}"
                print(f"[-] {msg}")
                return False, msg

            # Configure TLS context
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            cert_path = os.path.join(SCRIPT_DIR, "server.crt")
            key_path = os.path.join(SCRIPT_DIR, "server.key")

            # Check if certificate files exist
            if not os.path.exists(cert_path) or not os.path.exists(key_path):
                os.close(tun_fd)
                msg = f"TLS certificate files not found at {SCRIPT_DIR}"
                print(f"[-] {msg}")
                print("[-] Please generate server.crt and server.key before running")
                return False, msg

            context.load_cert_chain(certfile=cert_path, keyfile=key_path)
            print(f"[+] TLS certificate loaded: {cert_path} / {key_path}")

            # Start TCP listener
            try:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((self.host, self.port))
                listener.listen(128)
                # Give accept() a timeout so the accept loop can periodically
                # wake up and observe self.running == False. Without this, a
                # listener.close() from stop() will NOT unblock a thread that is
                # blocked in accept() on Linux, leaving port bound (EADDRINUSE).
                listener.settimeout(1.0)
            except Exception as e:
                os.close(tun_fd)
                print(f"[-] Failed to bind listener: {e}")
                return False, f"Failed to bind listener: {e}"

            self.tun_fd = tun_fd
            self.listener = listener
            self.running = True

            # Start dedicated TUN reader thread
            self.tun_thread = threading.Thread(target=self._tun_reader_loop, daemon=True)
            self.tun_thread.start()
            print("[+] TUN reader thread started")

            # Start accept loop thread
            self.accept_thread = threading.Thread(
                target=self._accept_loop, args=(context,), daemon=True
            )
            self.accept_thread.start()
            print(f"[+] TLS VPN server started, listening on port {self.port}...")

            return True, "VPN service started"

    def stop(self):
        """Stop the VPN service. Returns (success, message)."""
        with self._lock:
            if not self.running:
                return False, "VPN service is not running"

            self.running = False

            # Close listener to break the accept loop. Note: on Linux this does
            # not unblock a thread already blocked in accept(); the accept loop
            # relies on the socket timeout to notice self.running == False.
            if self.listener is not None:
                try:
                    self.listener.close()
                except Exception:
                    pass
                self.listener = None

            # Disconnect all connected clients
            with clients_lock:
                for client_socket in connected_clients:
                    try:
                        client_socket.close()
                    except Exception:
                        pass
                connected_clients.clear()

            # Close TUN interface to break the reader loop
            if self.tun_fd is not None:
                try:
                    os.close(self.tun_fd)
                except Exception:
                    pass
                self.tun_fd = None

            # Wait for the worker threads to actually exit so their file
            # descriptors (and the listening port) are fully released before
            # this call returns. Otherwise a subsequent start() may fail with
            # EADDRINUSE because the old listener socket is still alive.
            for t in (self.accept_thread, self.tun_thread):
                if t is not None and t.is_alive() and t is not threading.current_thread():
                    t.join(timeout=3.0)
            self.accept_thread = None
            self.tun_thread = None

            print("[+] VPN service stopped")
            return True, "VPN service stopped"

    def _tun_reader_loop(self):
        """Dedicated thread reads packets from TUN and broadcasts to all connected clients"""
        while self.running:
            try:
                ip_packet = os.read(self.tun_fd, 4096)
                if not ip_packet:
                    continue

                length = len(ip_packet)
                header = struct.pack("!H", length)
                packet_to_send = header + ip_packet

                # Broadcast to all connected clients
                with clients_lock:
                    failed_clients = []
                    for client_socket in connected_clients:
                        try:
                            client_socket.sendall(packet_to_send)
                        except Exception:
                            # Send failed - client disconnected
                            failed_clients.append(client_socket)

                    # Remove failed clients
                    for failed in failed_clients:
                        connected_clients.remove(failed)
                        try:
                            failed.close()
                        except Exception:
                            pass

            except Exception as e:
                if not self.running:
                    break
                print(f"[-] TUN read exception: {e}")
                # If an error occurs, wait and retry, don't exit the thread
                time.sleep(1)
                continue

    def _accept_loop(self, context):
        while self.running:
            try:
                client_socket, addr = self.listener.accept()
            except socket.timeout:
                # Expected: the listener timeout fires so we can re-check
                # self.running and exit promptly when stop() is called.
                continue
            except Exception as e:
                if not self.running:
                    break
                # listener 已被关闭（stop 或异常），线程应立即退出。否则
                # running 会一直停在 True，而端口其实已无人监听，导致
                # /api/status 显示为运行中却怎么也连不上。
                if self.listener is None or self.listener.fileno() == -1:
                    self.running = False
                    break
                print(f"[-] accept() failed: {e}")
                continue

            # TLS 握手必须放到独立线程里做，且要带超时。
            # 互联网扫描器、移动网络切换、NAT 超时都会留下“TCP 已建连但
            # 永不发送 ClientHello”的连接。如果在 accept 循环里同步握手，
            # 一个这样的连接就会把整个监听线程永久卡死，后续所有真实客户端
            # 只能堆积在 backlog 里，表现就是 TLS 握手一直超时。
            if not self._client_slots.acquire(blocking=False):
                print(f"[-] [{addr}] Too many pending handshakes, dropping connection")
                try:
                    client_socket.close()
                except Exception:
                    pass
                continue

            threading.Thread(
                target=self._handshake_and_serve,
                args=(context, client_socket, addr),
                daemon=True,
            ).start()

    def _handshake_and_serve(self, context, client_socket, addr):
        try:
            print(f"[+] [{addr}] New connection received, starting TLS handshake...")
            client_socket.settimeout(HANDSHAKE_TIMEOUT)
            tls_client = context.wrap_socket(client_socket, server_side=True)
            # 握手完成后恢复阻塞模式，数据转发阶段不设读超时。
            tls_client.settimeout(None)
            print(f"[+] [{addr}] TLS handshake completed successfully")
        except Exception as e:
            print(f"[-] [{addr}] TLS handshake failed: {e}")
            try:
                client_socket.close()
            except Exception:
                pass
            self._client_slots.release()
            return

        try:
            if self.running:
                self._handle_client(tls_client)
            else:
                try:
                    tls_client.close()
                except Exception:
                    pass
        finally:
            self._client_slots.release()

    def _handle_client(self, tls_socket):
        client_addr = tls_socket.getpeername()
        try:
            # === Phase 1: Authentication ===
            # 1. Read first 4 bytes (magic + Token length)
            header = tls_socket.recv(4)
            if len(header) < 4:
                print(f"[-] [{client_addr}] Authentication failed: incomplete header")
                tls_socket.close()
                return

            magic, token_len = struct.unpack("!2sH", header)
            if magic != b"AH":  # Auth Header
                print(f"[-] [{client_addr}] Authentication failed: invalid protocol header")
                tls_socket.close()
                return

            # 2. Read Token string
            token_bytes = tls_socket.recv(token_len)
            token = token_bytes.decode('utf-8')

            # 3. Verify Token
            if token in VALID_TOKENS:
                print(f"[+] [{client_addr}] Authentication succeeded, Token: {token}")
                tls_socket.sendall(b"OK")  # Reply success
            else:
                print(f"[-] [{client_addr}] Authentication failed: invalid Token: {token}")
                tls_socket.sendall(b"ER")  # Reply error
                tls_socket.close()
                return

            # === Add client to global list so TUN reader thread can broadcast packets back ===
            with clients_lock:
                connected_clients.append(tls_socket)
            print(f"[+] [{client_addr}] Client added to forwarding list, active clients: {len(connected_clients)}")
            print(f"[+] [{client_addr}] Connection established successfully")

            # === Phase 2: Packet forwarding ===
            # Responsibility: read IP packets from client → write to server TUN interface
            buffer = b""
            packet_count = 0
            while self.running:
                try:
                    data = tls_socket.recv(65535)
                    if not data:
                        print(f"[+] [{client_addr}] Client disconnected, connection closed")
                        break
                    buffer += data
                    packet_count += 1
                    while len(buffer) >= 2:
                        length = struct.unpack("!H", buffer[:2])[0]
                        if len(buffer) < 2 + length:
                            break
                        ip_packet = buffer[2:2 + length]
                        buffer = buffer[2 + length:]

                        # Write to Linux TUN interface
                        if self.tun_fd is not None:
                            os.write(self.tun_fd, ip_packet)
                except Exception as e:
                    print(f"[-] [{client_addr}] Client receive exception: {e}")
                    break

        except Exception as e:
            print(f"[-] [{client_addr}] Client handling exception: {e}")
        finally:
            # Remove client from global list
            with clients_lock:
                if tls_socket in connected_clients:
                    connected_clients.remove(tls_socket)
                    print(f"[+] [{client_addr}] Client removed, active clients: {len(connected_clients)}")
            try:
                tls_socket.close()
            except Exception:
                pass


# Single shared VPN service instance controlled by the API
vpn_server = VPNServer()

app = FastAPI(title="VPNTool Control API")

# Bearer token authentication for the control API
security = HTTPBearer()


def verify_admin_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Validate the Bearer token against ADMIN_TOKEN."""
    if credentials.credentials != ADMIN_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")
    return credentials.credentials


@app.get("/api/status")
def status(_: str = Depends(verify_admin_token)):
    return {"running": vpn_server.is_running()}


def load_server_list():
    """Load the server list clients can connect to from config.json."""
    config_path = os.path.join(SCRIPT_DIR, "config.json")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        print(f"[-] config.json is not a list, ignoring")
        return []
    except FileNotFoundError:
        print(f"[-] config.json not found at {config_path}")
        return []
    except Exception as e:
        print(f"[-] Failed to load config.json: {e}")
        return []


@app.post("/api/start_server")
def start_server(_: str = Depends(verify_admin_token)):
    success, message = vpn_server.start()
    return {"success": success, "message": message, "running": vpn_server.is_running()}


@app.get("/api/get_serv_list")
def get_serv_list(_: str = Depends(verify_admin_token)):
    """Return the server list clients can connect to (from config.json)."""
    return {"servers": load_server_list()}


@app.post("/api/stop_server")
def stop_server(_: str = Depends(verify_admin_token)):
    success, message = vpn_server.stop()
    return {"success": success, "message": message, "running": vpn_server.is_running()}


if __name__ == "__main__":
    # Launch the FastAPI control server. The VPN itself only starts once
    # /api/start_server is called, and stops on /api/stop_server.
    uvicorn.run(app, host="0.0.0.0", port=8000)
