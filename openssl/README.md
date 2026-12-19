# Optional OpenSSL 3 client

`rokio_openssl` wraps an owned nonblocking `TcpStream`. It requires
TLS 1.2 or later and validates the certificate chain and server name.
Ordinary Rokio builds do not link OpenSSL.

```rattle
use rokio::net::TcpStream;
use rokio_openssl::{Error, SslConnector, SslStream};

async fn secure(tcp: TcpStream) -> Result<SslStream, Error> {
    let tls = match SslConnector::new() { Ok(c) => c, Err(e) => return Err(e) };
    tls.connect(b"db.example.test", tcp).await
}
```

Use the expected service identity, even when connecting to a numeric
address. DNS names use SNI and subject alternative names. IP literals
use IP subject alternative names without SNI. The example uses system
roots. For a private CA use `SslConnector::with_ca_file(b"ca.pem")`.
Loading roots is synchronous, so reuse a connector. Names fit 253 ASCII
bytes, labels fit 63 bytes and CA paths fit 4095 bytes. There is no IDNA
conversion. `connect_with_alpn(name, tcp, protocol)` requires the peer
to select the one supplied protocol, which must fit 1 to 255 bytes.

The stream implements `AsyncRead` and `AsyncWrite`. A write accepts up
to 4096 bytes at a time. A blocked TLS write retains its data in the
stream. Use `flush().await` before waiting for a response. Reads and
shutdown also flush. Canceling a flush leaves the bytes queued. Retrying
a canceled multi-write operation from its beginning may duplicate a
prefix. Canceling a handshake drops its socket. Use `shutdown().await`
to send close_notify. Drop releases resources without waiting for I/O.

Handshake errors distinguish certificate verification codes, OpenSSL
errors, invalid input, ALPN failure and socket readiness errors.
After the handshake a clean peer shutdown reads as EOF. TLS protocol
failure or truncation returns -71. Writes after local shutdown return -32.
Use `tls_server_end_point` to obtain the RFC 5929 certificate digest.
The result is the number of bytes written or zero for an unsupported
signature algorithm. This adapter provides client connections only.

## Build and test

Run the following Bash block from the Rokio root with the self-hosted
compiler, a C linker driver and OpenSSL 3 development files. The
[manifest](manifest) keeps this optional target separate. The build
checks no proofs.

```bash
set -e
out="$(mktemp -d)"
objects=()
while read -r name root deps; do
 args=(--library-crates core,os --crate-name "$name")
 for dep in $deps; do
  args+=(--interface "$out/$dep.rti" --codegen-interface "$out/$dep.rtc")
 done
 rattle interface "${args[@]}" --output "$out/$name.rti" --codegen-output "$out/$name.rtc" "$root"
 rattle bodies "${args[@]}" --output "$out/$name.b" "$root"
 objects=("$out/$name.b" "${objects[@]}")
done < openssl/manifest
rattle object --crate-name app -O3 --whole-program --output "$out/app.o" "${objects[@]}"
rattle imports --crate-name app --output "$out/imports.o" "$out/app.o"
cc "$out/imports.o" -lssl -lcrypto -o "$out/image"
rattle link --unproved --crate-name app --output "$out/test" --image "$out/image" "$out/app.o"
"$out/test" </dev/null
```

Empty input checks invalid CA paths. For the [loopback test](tests.rt)
provide a decimal port on stdin and a temporary CA in `ca.pem`. Use a
server certificate for `db.example.test`. The peer accepts five sockets
in order.

1. Expect an immediate disconnect for a name containing a NUL.
2. Withhold the handshake reply until the client times out and closes.
3. Complete TLS without ALPN and expect a disconnect.
4. Complete TLS and delay reading for 300 ms. Expect 512 blocks of
   4096 copies of the block index modulo 256, starting at zero.
   Send 32 repetitions of bytes 0 through 255 in fragments. Exchange
   close_notify alerts.
5. Complete TLS and close the socket without a TLS shutdown.

Repeat with TLS 1.2 and TLS 1.3. The TLS sessions must use the expected
DNS name in SNI.
