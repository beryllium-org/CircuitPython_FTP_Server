from os import listdir, remove, getcwd, chdir, stat, mkdir, rmdir, rename
from time import monotonic, localtime, sleep
from storage import remount
from gc import collect

_enc = "UTF-8"  # We currently only support UTF-8

# Errnos treated as "no data right now" across the stacks we run on
# (espidf/LWIP, BSD, winsock). Anything else is a real error.
_would_block = (11, 35, 115, 119, 10035, 10060)
# EADDRINUSE on espidf (112) and Linux (98), for the post-reload bind retry.
_eaddrinuse = (112, 98)
# EINPROGRESS/EWOULDBLOCK-family errnos from a non-blocking connect.
_econnecting = (115, 119, 120, 10035, 10036, 10037, 114)
# 120: lwIP/ESP-IDF EALREADY — connect() called on a socket whose handshake
# is still running (the state machine re-calls connect() to poll it).
_eisconn = (106, 10056)

_months = (
    b"Jan", b"Feb", b"Mar", b"Apr", b"May", b"Jun",
    b"Jul", b"Aug", b"Sep", b"Oct", b"Nov", b"Dec",
)

_feats = b"211-Features:\r\n EPSV\r\n PASV\r\n REST STREAM\r\n SIZE\r\n UTF8\r\n211 End.\r\n"

_msgs = {  # Static replies. Dynamic ones are built on the spot.
    "501": b"501 Syntax error in parameters or arguments.",
    "502": b"502 Command not implemented.",
    "504": b"504 Command not implemented for that parameter.",
    "230": b"230 User logged in, proceed.",
    "331": b"331 User name okay, need password.",
    "220": b"220 Welcome!",
    "215": b"215 UNIX Type: L8.",
    "550": b"550 Requested action not taken. File or directory not found.",
    "250": b"250 Command successful.",
    "530": b"530 User not logged in.",
    "503": b"503 Bad sequence of commands.",
    "200": b"200 Ok.",
    "221": b"221 Goodbye!",
    "421": b"421 Service not available, closing control connection.",
    "425": b"425 Can't open data connection.",
    "426": b"426 Connection closed, transfer aborted.",
    "451": b"451 Requested action aborted: local error in processing.",
    "226": b"226 Transfer complete.",
    "225": b"225 Data connection open, no transfer in progress.",
    "350": b"350 Ready for RNTO.",
    "553": b"553 Requested action not taken. File name not allowed.",
}


class ftp:
    def __init__(
        self,
        pool,
        ip,
        port=21,
        authlist={},
        maxcache=2,
        maxbuf=2880,
        auth_timeout=120,
        verbose=False,
        root=None,
        stall_timeout=30,
    ) -> None:
        # Public
        self.pasv_port = 20  # This port will be used for pasv connections.
        self.data_ip = None
        self.data_port = None
        if auth_timeout < 0:
            raise ValueError("auth_timeout must be at least 0!")
        self.auth_timeout = auth_timeout
        self.tx_size = 2048
        """
        The file transmission speed used to send files.
        If you set it too high, packets will be cut by the network stack and it will be slower,
        due to the retries.
        """
        self.deinited = False
        self.verbose = verbose  # Print some useful logs.
        # maxcache is kept for API compatibility only. The old pre-write cache
        # doubled the ram cost of every upload for no measurable gain, so
        # incoming data is now written straight out of the rx buffer.
        if maxcache < 2:
            raise ValueError("Cache must be at least 2 times the buffer!")
        self._max_cache = maxcache
        self.mode = False  # False == "I", True = "A"
        self.ro = False  # Set to True to reject writes.
        self.root = root  # Optional: chroot-ish prefix. None == whole filesystem.
        self._stall = stall_timeout  # Seconds a send may stall before the peer is declared dead.

        # Private
        self._pool = pool
        self._socket = self._get_sock()
        self._bind_retry(self._socket, (ip, port))
        self._socket.listen(4)  # Room for the active client, strays and the backlog.
        self._iptup = (ip, port)
        self._conn = None
        self._client = None
        self._client_pasv = None
        self._rx_buf = bytearray(maxbuf)
        self._maxbuf = maxbuf
        self._linebuf = bytearray()  # Control commands split across packets.
        self._authenticated = not bool(len(authlist))
        self._pasv = False
        self._pasv_sock = None
        self._data_socket = None
        self._pollt = monotonic()
        self._authlist = authlist
        self._tmpuser = None
        self._timer = None
        self._rename_from = None
        self._rest = 0  # REST offset, consumed by the next RETR/STOR.
        self._cr_hold = b""  # Held byte for ASCII mode conversion.
        self._xfer_ok = True  # Last STOR ended with a clean EOF.
        self._ctl_dead = False  # A control send failed: the peer is gone.
        self._strays = []  # Queued connections waiting for the slot.
        self._last_rx = monotonic()  # Last time the active client spoke.
        if root is not None:
            if not root.startswith("/"):
                raise ValueError("root must be an absolute path!")
            chdir(root)
            self._root = root if root.endswith("/") else root + "/"
        else:
            self._root = None

    @property
    def max_cache(self) -> int:
        """
        The maximum file cache in ram.
        Whatever value is set is then multiplied by the buffer size.

        Kept for API compatibility. The write path no longer buffers,
        this only records the setting.
        """
        return self._max_cache

    @max_cache.setter
    def max_cache(self, value) -> None:
        if value < 2:
            raise ValueError("Cache must be at least 2 times the buffer!")
        self._max_cache = value

    @property
    def user(self):
        if self.deinited or not self.authenticated:
            return
        # Returns the connected username, if it exists.
        return self._tmpuser if self._tmpuser is not None else ""

    @property
    def pasv(self) -> None:
        # Returns True if a passive connection is active
        if self.deinited:
            return None
        return self._pasv

    @property
    def authenticated(self) -> bool:
        if self.deinited:
            return None
        return self._authenticated

    @property
    def connected(self) -> bool:
        # Is a client connected
        if self.deinited:
            return None
        return self._conn is not None

    def disconnect(self) -> None:
        # Disconnect and clear the connections.
        if self.deinited:
            return
        self._reset_data_sock()
        if self._conn is not None:
            if self.verbose:
                print("Disconnected {}:{}".format(self.client[0], self.client[1]))
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None
        self._linebuf = bytearray()
        self._authenticated = not bool(len(self._authlist))
        self._rename_from = None
        self._rest = 0
        self._ctl_dead = False
        chdir(self._root if self._root is not None else "/")

    @property
    def client(self):
        """
        Returns a tuple with the connected client's ip and port.
        If no connection, returns None.
        """
        if self.deinited:
            return None
        return self._client if self.connected else None

    def serve_till_quit(self) -> None:
        # Run the server till a client exits.
        if self.deinited:
            return
        while not self.poll():
            pass

    def serve(self) -> None:
        # Run the server forever
        if self.deinited:
            return
        while True:
            self.poll()

    def poll(self) -> bool:
        """
        This is what runs the server. You need this to run in a while True.
        serve() and serve_till_quit() do this.

        This function returns False every time, except if on this loop, it disconnected a client.
        For this condition, both manual disconnections and lost connections count, since filezilla
        is not very kind to us.
        It will not return True for a client that was kicked due to the auth timeout.
        """
        if self.deinited:
            return False
        res = False
        if self._ensure_conn():
            return True
        if self._ctl_dead:  # A send already proved the peer is gone.
            self.disconnect()
            return True
        if self._conn is not None:
            if (not self.authenticated) and (
                monotonic() - self._timer > self.auth_timeout
            ):
                if self.verbose:
                    print("Auth timeout, kicking.")
                self.disconnect()
                return res
            # Serve the existing client first: if it is dead, the disconnect
            # happens now and a queued new client is accepted below, instead
            # of being refused against a corpse.
            if self._read_control():
                return True
        if not self._connect():
            return res
        return res

    def _read_control(self) -> bool:
        # Reads and dispatches pending commands. Returns True if the client
        # disconnected (or quit) during this poll.
        try:
            size = self._conn.recv_into(self._rx_buf, self._maxbuf)
        except OSError as err:
            if self._is_wouldblock(err):
                return False
            self.disconnect()  # Connection is dead.
            return True
        if size == 0:  # The client went away without saying goodbye.
            self.disconnect()
            return True
        self._last_rx = monotonic()
        return self._process_rx(size)

    def _process_rx(self, size) -> bool:
        # Feeds freshly received bytes into the line buffer and dispatches.
        # Returns True if the client disconnected (QUIT).
        self._linebuf += bytes(memoryview(self._rx_buf)[:size])
        # Garbage flood without a single newline: drop it, keep serving.
        if len(self._linebuf) > self._maxbuf * 8:
            self._linebuf = bytearray()
            self._send("501")
            return False
        while True:
            idx = self._linebuf.find(b"\n")
            if idx < 0:
                break
            line = bytes(self._linebuf[:idx]).rstrip(b"\r")
            self._linebuf = self._linebuf[idx + 1 :]
            try:
                line = line.decode(_enc)
            except UnicodeError:
                self._send("501")
                continue
            if self.verbose:
                print("Command:", line)
            if not self._dispatch(line):
                return True
        collect()
        return False

    def _dispatch(self, line) -> bool:
        # Runs one command line. Returns False if QUIT disconnected the client.
        if line == "QUIT":
            self._send("221")
            self.disconnect()
            return False
        data = line.split(" ")
        upper = data[0].upper()
        handler = _handlers.get(upper)
        if handler is None:
            self._send("502")
            if self.verbose:
                print("Unknown command:", data[0])
            return True
        try:
            if upper in _arg_cmds or upper in ("LIST", "NLST"):
                arg = self._join_arg(data)
                if arg is None and upper in _arg_cmds:
                    self._send("501")
                    return True
                return handler(self, arg)
            return handler(self, data)
        except OSError:
            self._send("550")
        except Exception:
            self._send("451")
            if self.verbose:
                print("Command error:", data[0])
        return True

    @staticmethod
    def _join_arg(data):
        # Path arguments may contain spaces and optional quoting.
        if len(data) < 2:
            return None
        arg = " ".join(data[1:])
        if len(arg) >= 2 and arg[0] == '"' and arg[-1] == '"':
            arg = arg[1:-1]
        return arg

    def deinit(self) -> None:
        # Destroy the object effectively
        if self.deinited:
            return
        self.disconnect()
        for stray, _ in getattr(self, "_strays", []):
            try:
                stray.close()
            except OSError:
                pass
        self.deinited = True  # Set before releasing, the properties check it.
        for attr in (
            "pasv_port",
            "data_ip",
            "data_port",
            "auth_timeout",
            "tx_size",
            "verbose",
            "_max_cache",
            "mode",
            "ro",
            "root",
            "_pool",
            "_socket",
            "_data_socket",
            "_iptup",
            "_conn",
            "_client",
            "_client_pasv",
            "_rx_buf",
            "_maxbuf",
            "_linebuf",
            "_authenticated",
            "_pasv",
            "_pasv_sock",
            "_pollt",
            "_authlist",
            "_tmpuser",
            "_timer",
            "_rename_from",
            "_rest",
            "_cr_hold",
            "_stall",
            "_root",
        ):
            try:
                delattr(self, attr)
            except AttributeError:
                pass

    # Internal functions past this point. Do not touch. Or do. Idc.

    @staticmethod
    def _is_wouldblock(err) -> bool:
        eno = getattr(err, "errno", None)
        return eno is None or eno in _would_block

    def _sock_send(self, sock, data, deadline) -> bool:
        # Blocking send with a stall deadline. Returns False if the peer is gone.
        mv = memoryview(data)
        sent = 0
        last = monotonic()
        while sent < len(mv):
            try:
                n = sock.send(mv[sent:])
                if n:
                    sent += n
                    last = monotonic()
            except OSError as err:
                if self._is_wouldblock(err):
                    if monotonic() - last > deadline:
                        return False
                    continue
                return False
        return True

    def _s_send(self, data) -> bool:
        if self._conn is None:
            return False
        ok = self._sock_send(self._conn, data, self._stall)
        if not ok:
            self._ctl_dead = True
        return ok

    def _d_send(self, data) -> bool:
        return self._sock_send(self._data_socket, data, self._stall)

    def _send(self, code, extra=None) -> bool:
        text = _msgs.get(code)
        if text is None:
            text = code.encode(_enc)
        if extra is not None:
            text = text + b" " + extra
        return self._s_send(text + b"\r\n")

    def _bind_retry(self, sock, addr) -> None:
        # A VM reload kills the old server without running deinit, leaving the
        # port bound/TIME_WAIT: release it if the socket allows, then retry.
        # Same approach as the telnet console.
        try:
            sock.setsockopt(0x0001, 0x0002, 1)  # SOL_SOCKET, SO_REUSEADDR
        except (AttributeError, NotImplementedError, OSError):
            pass
        for _ in range(25):
            try:
                sock.bind(addr)
                return
            except OSError as err:
                if getattr(err, "errno", None) not in _eaddrinuse:
                    raise
                sleep(0.2)
        raise OSError(_eaddrinuse[0])  # port still held after 5s

    def _get_sock(self):
        sock = self._pool.socket(self._pool.AF_INET, self._pool.SOCK_STREAM)
        try:
            sock.setsockopt(0x0001, 0x0002, 1)  # SOL_SOCKET, SO_REUSEADDR
        except (AttributeError, NotImplementedError, OSError):
            pass
        sock.setblocking(False)
        return sock

    def _resolve(self, path) -> str:
        # Lexical normalization. With a root set, it doubles as the chroot:
        # "/" is the root, anything escaping it is refused.
        if self._root is None:
            return path
        if path.startswith("/"):
            path = self._root + path[1:]
        else:
            path = getcwd() + "/" + path
        parts = []
        for part in path.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    raise OSError(2)  # Popping above the root.
                parts.pop()
            else:
                parts.append(part)
        full = "/" + "/".join(parts)
        root = self._root.rstrip("/")
        if full != root and not full.startswith(self._root):
            raise OSError(2)
        return full

    def _chrooted(self, path) -> str:
        # Client-visible path with the root stripped off, for PWD.
        if self._root is None:
            return path
        root = self._root.rstrip("/")
        return path[len(root) :] or "/"

    def _user(self, data) -> None:
        # Username reading.
        if len(data) < 2:
            self._send("501")
            return
        if len(self._authlist):
            user = data[1]
            if user not in self._authlist.keys():
                self._send("530")
            elif self._authlist[user] is None:
                self._send("230")
                self._authenticated = True
                self._tmpuser = user
                self._logon()
            else:
                self._send("331")
                self._tmpuser = user
        else:
            self._send("230")

    def _pass(self, data) -> None:
        # Read the password and auth if correct.
        if len(data) < 2:
            self._send("501")
            return
        if self._tmpuser is None or not len(self._authlist):
            self._send("503")
            return
        if data[1] == self._authlist[self._tmpuser]:
            self._send("230")
            self._authenticated = True
            self._logon()
        else:
            # 530, never a success code.
            self._send("530")
            self.disconnect()

    def _syst(self, data) -> None:
        if not self._authcheck():
            return
        self._send("215")

    def _retr(self, filen) -> None:
        if not self._authcheck():
            return
        try:
            filen = self._resolve(filen)
        except OSError:
            self._send("550")
            return
        if not self._enable_data():
            self._send("425")
            return
        try:
            f = open(filen, "rb")
        except OSError:
            self._send("550")
            self._disable_data()
            return
        ok = self._send("150", b"Here comes the file.")
        if ok:
            rest = self._rest
            self._rest = 0
            try:
                if rest:
                    f.seek(rest)
                while ok:
                    collect()
                    dat = f.read(self.tx_size)  # Reading in chunks
                    if not dat:
                        break
                    if self.mode:
                        dat = self._ascii_tx(dat)
                        if not dat:
                            continue
                    if not self._d_send(dat):
                        ok = False
                        self._send("426")
                if ok and self._cr_hold:  # Stray trailing CR in ASCII mode.
                    self._d_send(self._cr_hold)
                    self._cr_hold = b""
            except OSError:
                ok = False
                self._send("550")
            finally:
                f.close()
        self._disable_data()
        if ok:
            self._send("226")

    def _ascii_tx(self, dat):
        # LF -> CRLF for RETR. A trailing bare CR is held for the next chunk.
        hold = self._cr_hold
        self._cr_hold = b""
        if hold:
            dat = hold + dat
        if dat.endswith(b"\r"):
            self._cr_hold = b"\r"
            dat = dat[:-1]
        return dat.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")

    def _ascii_rx(self, dat):
        # CRLF -> LF for STOR/APPE. A trailing bare CR is held for the next chunk.
        hold = self._cr_hold
        self._cr_hold = b""
        if hold:
            dat = hold + dat
        if dat.endswith(b"\r"):
            self._cr_hold = b"\r"
            dat = dat[:-1]
        return dat.replace(b"\r\n", b"\n")

    def _stor(self, filen, append=False) -> None:
        if not self._authcheck():
            return
        if self.ro:
            self._send("553")
            return
        try:
            filen = self._resolve(filen)
        except OSError:
            self._send("550")
            return
        if not self._enable_data():
            self._send("425")
            return
        if not self._send("150", b"Opening data connection."):
            self._disable_data()
            return
        self._xfer_ok = True
        try:
            remount("/", False)
            try:
                self._stor_rx(filen, append)
            finally:
                remount("/", True)
            self._disable_data()
            # A data connection that died mid-stream is NOT a complete
            # transfer: the client must see 426, not 226.
            self._send("226" if self._xfer_ok else "426")
        except OSError:
            self._disable_data()
            self._send("550")

    def _stor_append(self, filen) -> None:
        self._stor(filen, True)

    def _stor_rx(self, filen, append) -> None:
        rest = self._rest
        self._rest = 0
        if rest:
            f = open(filen, "r+b")  # Resume: no truncation.
        elif append:
            # APPE creates the file if it does not exist (RFC 959).
            f = open(filen, "ab")
        else:
            f = open(filen, "wb")
        try:
            if rest:
                f.seek(rest)
            while True:
                try:
                    size = self._data_socket.recv_into(self._rx_buf, self._maxbuf)
                except OSError as err:
                    if self._is_wouldblock(err):
                        collect()
                        continue
                    # ECONNRESET/ETIMEDOUT mid-stream: the client never
                    # finished. Anything else is also not a clean EOF.
                    self._xfer_ok = False
                    break
                if size == 0:  # Clean EOF: the client is done.
                    break
                dat = bytes(memoryview(self._rx_buf)[:size])
                if self.mode:
                    dat = self._ascii_rx(dat)
                    if not dat:
                        continue
                f.write(dat)
                collect()
            if self._cr_hold:  # Stray trailing CR in ASCII mode.
                f.write(self._cr_hold)
                self._cr_hold = b""
        finally:
            f.close()

    def _type(self, data) -> None:
        if not self._authcheck():
            return
        if len(data) < 2:
            self._send("501")
            return
        modeset = data[1]
        if modeset == "I" or (modeset == "L" and len(data) > 2 and data[2] == "8"):
            self.mode = False
            self._send("200")
        elif modeset == "A":
            self.mode = True
            self._send("200")
        else:
            self._send("504")

    def _size(self, filen) -> None:
        if not self._authcheck():
            return
        try:
            filen = self._resolve(filen)
            self._s_send(b"213 " + str(stat(filen)[6]).encode(_enc) + b"\r\n")
        except OSError:
            self._s_send(b"550 SIZE could not be detected.\r\n")

    def _cdup(self, data) -> None:
        if not self._authcheck():
            return
        self._cwd_priv("..")

    def _cwd_priv(self, ndr) -> None:
        try:
            ndr = self._resolve(ndr)
            stat(ndr)  # Confirm it exists before handing over the cwd.
            chdir(ndr)
            self._send("250")
        except OSError:
            self._send("550")

    def _pwd(self, data) -> None:
        if not self._authcheck():
            return
        self._s_send(b'257 "' + self._chrooted(getcwd()).encode(_enc) + b'" is the current directory.\r\n')

    def _cwd(self, ndr) -> None:
        if not self._authcheck():
            return
        self._cwd_priv(ndr)

    def _pasv_open(self) -> bool:
        # Shared listener setup for PASV/EPSV. The listener is PERSISTENT:
        # bound and listening once, reused for every transfer. Rebinding the
        # pasv_port after each transfer wedges on lwIP boards (no working
        # SO_REUSEADDR: close -> rebind stalls the server for seconds while
        # the client's data connects hit an unbound port).
        self._reset_data_sock()
        self._pasv = True
        if self._pasv_sock is not None:
            return True
        sock = self._get_sock()
        try:
            self._bind_retry(sock, (self._iptup[0], self.pasv_port))
            sock.listen(2)
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            self._send("425")
            return False
        self._pasv_sock = sock
        return True

    def _enpasv(self, data) -> None:
        if not self._authcheck():
            return
        if not self._pasv_open():
            return
        p = self.pasv_port
        self._s_send(
            b"227 Entering Passive Mode ("
            + self._iptup[0].replace(".", ",").encode(_enc)
            + b","
            + str(p // 256).encode(_enc)
            + b","
            + str(p % 256).encode(_enc)
            + b").\r\n"
        )

    def _enepsv(self, data) -> None:
        if not self._authcheck():
            return
        if not self._pasv_open():
            return
        self._s_send(
            b"229 Entering Extended Passive Mode (|||"
            + str(self.pasv_port).encode(_enc)
            + b"|)\r\n"
        )

    def _port(self, data) -> None:
        if not self._authcheck():
            return
        if len(data) < 2:
            self._send("501")
            return
        spl = data[1].split(",")
        if len(spl) != 6:
            self._send("501")
            return
        try:
            port = (256 * int(spl[4])) + int(spl[5])
        except ValueError:
            self._send("501")
            return
        if port < 1 or port > 65535:
            self._send("501")
            return
        self._reset_data_sock()
        self._pasv = False
        # Bounce protection: the data connection may only go back to the peer.
        # The announced IP is parsed but deliberately ignored.
        self.data_ip = self._client[0]
        self.data_port = port
        self._send("200")

    def _feat(self, data) -> None:
        self._s_send(_feats)

    def _help(self, data) -> None:
        self._s_send(
            b"214 Supported: USER PASS SYST PWD CWD CDUP LIST NLST PORT PASV EPSV "
            b"SIZE TYPE NOOP RETR STOR APPE DELE RMD MKD RNFR RNTO FEAT HELP OPTS "
            b"REST MODE STRU ABOR QUIT.\r\n"
        )

    def _opts(self, data) -> None:
        if len(data) < 2:
            self._send("501")
            return
        opt = data[1].upper()
        if opt == "UTF8" or opt == "UTF-8":
            self._send("200")
        else:
            self._send("501")

    def _rest_cmd(self, data) -> None:
        if not self._authcheck():
            return
        if len(data) < 2:
            self._send("501")
            return
        try:
            offset = int(data[1])
        except ValueError:
            self._send("501")
            return
        if offset < 0:
            self._send("501")
            return
        self._rest = offset
        self._s_send(
            b"350 Restarting at "
            + str(offset).encode(_enc)
            + b". Send STORE or RETRIEVE to initiate transfer.\r\n"
        )

    def _mode_stru(self, data) -> None:
        # Only Stream mode and File structure exist here. Say so politely.
        if len(data) >= 2 and (data[1] == "S" or data[1] == "F"):
            self._send("200")
        else:
            self._send("504")

    def _list(self, arg, names_only=False) -> None:
        if not self._authcheck():
            return
        # LIST may carry flags ("LIST -la"); drop anything starting with "-".
        dirl = None
        if arg is not None:
            for token in arg.split(" "):
                if token and token[0] != "-":
                    dirl = token
                    break
        try:
            target = getcwd() if dirl is None else self._resolve(dirl)
            if not stat(target)[0] & 0x4000:
                raise OSError  # A file, not a directory.
            listing = listdir(target)
        except OSError:
            self._send("550")
            return
        if not self._enable_data():
            self._send("425")
            return
        if not self._send("150", b"Here comes the directory listing."):
            self._disable_data()
            return
        now = localtime()[0]  # Current year, for the ls-style time field.
        ok = True
        for i in listing:
            try:
                stati = stat(target + ("" if target.endswith("/") else "/") + i)
            except OSError:
                continue  # Vanished mid-listing, not fatal.
            if names_only:
                line = i.encode(_enc) + b"\r\n"
            else:
                isdir = bool(stati[0] & 0x4000)
                date_sr = localtime(max(min(2145916800, stati[9]), 946684800))
                day = str(date_sr[2])
                if len(day) < 2:
                    day = " " + day
                if date_sr[0] == now:
                    when = "{:02d}:{:02d}".format(date_sr[3], date_sr[4])
                else:
                    when = str(date_sr[0])
                line = (
                    ("drwxr-xr-x" if isdir else "-rw-r--r--")
                    + "   1 nobody    nobody        {} {} {} {} {}".format(
                        stati[6], _months[date_sr[1] - 1].decode(), day, when, i
                    )
                ).encode(_enc) + b"\r\n"
            if not self._d_send(line):
                ok = False
                break
        self._disable_data()
        self._send("226" if ok else "426")

    def _nlst(self, arg) -> None:
        self._list(arg, True)

    def _dele(self, filen) -> None:
        if not self._authcheck():
            return
        if self.ro:
            self._send("553")
            return
        try:
            filen = self._resolve(filen)
            remount("/", False)
            try:
                remove(filen)
            finally:
                remount("/", True)
            self._send("250")
        except OSError:
            self._send("550")

    def _rmd(self, dirname) -> None:
        if not self._authcheck():
            return
        if self.ro:
            self._send("553")
            return
        try:
            dirname = self._resolve(dirname)
            remount("/", False)
            try:
                rmdir(dirname)
            finally:
                remount("/", True)
            self._send("250")
        except OSError:
            self._send("550")

    def _mkd(self, dirname) -> None:
        if not self._authcheck():
            return
        if self.ro:
            self._send("553")
            return
        try:
            dirname = self._resolve(dirname)
            remount("/", False)
            try:
                mkdir(dirname)
            finally:
                remount("/", True)
            self._s_send(b'257 "' + dirname.encode(_enc) + b'" created.\r\n')
        except OSError:
            self._send("550")

    def _rnfr(self, filen) -> None:
        if not self._authcheck():
            return
        try:
            self._rename_from = self._resolve(filen)
            stat(self._rename_from)  # RFC: 550 if the source does not exist.
        except OSError:
            self._rename_from = None
            self._send("550")
            return
        self._send("350")

    def _rnto(self, filen) -> None:
        if not self._authcheck():
            return
        if self._rename_from is None:
            self._send("503")
            return
        if self.ro:
            self._send("553")
            self._rename_from = None
            return
        try:
            filen = self._resolve(filen)
            remount("/", False)
            try:
                rename(self._rename_from, filen)
            finally:
                remount("/", True)
            self._send("250")
        except OSError:
            self._send("550")
        finally:
            self._rename_from = None

    def _abor(self, data) -> None:
        # No transfer is in progress while we are reading commands.
        self._reset_data_sock()
        self._send("225")

    def _noop(self, data) -> None:
        self._send("200")

    def _enable_data(self) -> bool:
        # Establishes the data connection. Called before the 150 reply.
        if self._pasv:
            if self._pasv_sock is None:
                return False
            if self.verbose:
                print("Waiting for PASV connect.. ", end="")
            timeout = monotonic()
            while (monotonic() - timeout) < 15:
                try:
                    self._data_socket, self._client_pasv = self._pasv_sock.accept()
                    self._data_socket.setblocking(False)
                    if self.verbose:
                        print("Enabled PASV.")
                    self._drain_pasv()
                    return True
                except OSError as err:
                    if not self._is_wouldblock(err):
                        break
            if self.verbose:
                print("PASV timed out!")
            self._disable_data()
            return False
        # ACTIVE: connect out to the peer. Bounce-safe: peer IP only.
        if self.data_port is None:
            return False
        if self.verbose:
            print("Connecting to ACTIVE socket..")
        sock = self._get_sock()
        if not self._connect_active(sock, (self.data_ip, self.data_port)):
            try:
                sock.close()
            except OSError:
                pass
            return False
        self._data_socket = sock
        if self.verbose:
            print("Enabled ACTIVE.")
        return True

    def _connect_active(self, sock, addr) -> bool:
        # Prefer a timeout-guarded blocking connect, fall back to a
        # non-blocking state machine for stacks without settimeout().
        try:
            sock.settimeout(15)
            sock.connect(addr)
            sock.setblocking(False)
            return True
        except (AttributeError, NotImplementedError):
            pass
        except OSError:
            pass  # Retry in the state machine below.
        try:
            sock.setblocking(False)
        except OSError:
            pass
        deadline = monotonic()
        while (monotonic() - deadline) < 15:
            try:
                sock.connect(addr)
                return True
            except OSError as err:
                eno = getattr(err, "errno", None)
                if eno in _econnecting:
                    sleep(0.1)
                    continue
                if eno in _eisconn:
                    return True
                if self.verbose:
                    print("ACTIVE connect failed:", err)
                return False
        if self.verbose:
            print("ACTIVE connect timed out!")
        return False

    def _drain_pasv(self) -> None:
        # Clients that pre-open a pile of sockets: keep the first, drop the rest.
        while True:
            try:
                extra, addr = self._pasv_sock.accept()
                try:
                    extra.close()
                except OSError:
                    pass
            except OSError:
                return

    def _disable_data(self):
        self._reset_data_sock()

    def _adopt(self, conn, client) -> bool:
        # Takes a freshly accepted connection as the active client.
        self._conn, self._client = conn, client
        self._conn.setblocking(False)
        self._linebuf = bytearray()
        self._ctl_dead = False
        self._last_rx = monotonic()
        if not self._s_send(_msgs["220"] + b"\r\n"):
            self.disconnect()
            return False
        if self.verbose:
            print("Connected client from {}:{} (idle={:.3f}, strays={})".format(client[0], client[1], monotonic() - self._last_rx, len(self._strays)))
        if not self.authenticated:
            self._timer = monotonic()
        return True

    def _connect(self) -> bool:
        if self._conn is not None:
            # One client at a time, but eager strays (gvfs queues a control
            # connection per pending operation) are stashed instead of being
            # refused with 421: refusal makes parallelizing clients thrash
            # through reconnect storms.
            if len(self._strays) < 2:
                try:
                    self._strays.append(self._socket.accept())
                except OSError:
                    pass
            # Fairness: if the active client went quiet while others are
            # waiting, rotate the slot. Quiet clients re-establish their
            # connection on the next operation. Strays beyond the stash are
            # never accepted: they wait in the listen backlog (or retransmit
            # their SYN), which clients handle far better than a 421 greeting,
            # which gvfs reports as a fatal "server busy".
            if self._strays and (monotonic() - self._last_rx > 2):
                if self.verbose:
                    print("Rotating to a queued client.")
                self.disconnect()
            if self._conn is not None:
                return True
        if self._strays:
            conn, client = self._strays.pop(0)
            return self._adopt(conn, client)
        try:
            conn, client = self._socket.accept()
        except OSError:  # No connection took place.
            return False
        return self._adopt(conn, client)

    def _ensure_conn(self) -> bool:
        if not self.connected:
            return False
        try:
            if monotonic() - self._pollt > 1:
                self._conn.send(b"")
                self._pollt = monotonic()
        except OSError:
            self.disconnect()
            return True
        return False

    def _reset_data_sock(self) -> None:
        if self.deinited:
            return
        if self._data_socket is not None:
            try:
                self._data_socket.close()
            except OSError:
                pass
            self._data_socket = None
        # _pasv_sock stays: it is the persistent data listener (see _pasv_open).
        self._cr_hold = b""

    def _authcheck(self) -> bool:
        if not self.authenticated:
            self._send("530")
        return self.authenticated

    def _logon(self) -> None:
        if self.verbose:
            print(
                "Logged in {} from {}:{}".format(
                    self._tmpuser, self.client[0], self.client[1]
                )
            )


_arg_cmds = ("CWD", "DELE", "RMD", "MKD", "SIZE", "RETR", "STOR", "APPE", "RNFR", "RNTO")

_handlers = {
    "USER": ftp._user,
    "PASS": ftp._pass,
    "SYST": ftp._syst,
    "PWD": ftp._pwd,
    "CWD": ftp._cwd,
    "CDUP": ftp._cdup,
    "LIST": ftp._list,
    "NLST": ftp._nlst,
    "PORT": ftp._port,
    "PASV": ftp._enpasv,
    "EPSV": ftp._enepsv,
    "SIZE": ftp._size,
    "TYPE": ftp._type,
    "NOOP": ftp._noop,
    "RETR": ftp._retr,
    "STOR": ftp._stor,
    "APPE": ftp._stor_append,
    "DELE": ftp._dele,
    "RMD": ftp._rmd,
    "MKD": ftp._mkd,
    "RNFR": ftp._rnfr,
    "RNTO": ftp._rnto,
    "FEAT": ftp._feat,
    "HELP": ftp._help,
    "OPTS": ftp._opts,
    "REST": ftp._rest_cmd,
    "MODE": ftp._mode_stru,
    "STRU": ftp._mode_stru,
    "ABOR": ftp._abor,
}
