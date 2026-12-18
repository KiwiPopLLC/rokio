# Rokio

Rokio is a single-threaded async runtime for [Rattle](https://github.com/anthropics/rattle).
Its first use case is a loopback TCP server that keeps serving other clients
while one is idle or slow to read.

**Experimental.** Use trusted local inputs on x86-64 Linux. The reference
compiler produces an unproved executable. This build has no production
safety guarantees.

## A scoped runtime

```rust
use rokio::runtime::Runtime;
use rokio::task::yield_now;
use rokio::time::sleep;

async fn increment(counter: &mut u32) {
    yield_now().await;
    *counter += 1;
}

fn main() -> u8 {
    let mut counter = 0u32;
    let result = Runtime::new()
        .spawn(increment(&mut counter))
        .spawn(sleep(10))
        .run();
    match result {
        Ok(()) => if counter == 1 { 0 } else { 1 },
        Err(_) => 2,
    }
}
```

- `spawn` consumes the builder and adds a future to a typed group. The group
  can borrow stack data because it never outlives its scope. All tasks are
  chosen before the runtime starts.
- `run()` waits for the whole group. `block_on(root)` returns the root's
  output and cancels unfinished siblings. Use `rokio::block_on(future)`
  for just one future. Runtime errors are negative Linux error numbers.
- Each task holds a Rattle `pin` field. Only a live task can yield a pinned
  reference to its future. Completion replaces the task in place and
  drops the future immediately. The `Drop` bound makes cancellation explicit.
- Each turn visits the group in spawn order and polls each ready task at
  most once. A future must cooperate by yielding or waiting. A self-wake
  requests another turn, and multiple wakes coalesce. If nothing can wake
  the remaining tasks, the driver returns `-EDEADLK`.
- `time::sleep(ms)` uses a monotonic deadline. The driver rounds the time
  left up to milliseconds just before calling `epoll_wait`.

## Porting Tokio code

Use the same module and method names as [Tokio](https://docs.rs/tokio/latest/tokio/).
The [TCP test](tests/net/main.rt) uses these paths together.

| Import from Rokio | Operations | Current Rattle behavior |
| --- | --- | --- |
| `runtime::Runtime` | `new`, `spawn`, `block_on` | Scoped groups with a single driver thread |
| `task::yield_now` | `yield_now().await` | Yield for one turn |
| `time::sleep` | `sleep(ms).await` | A `u32` count of milliseconds |
| `net::TcpListener` | `bind(port).await`, `local_addr()`, `accept().await` | IPv4 loopback only. Accept returns the stream alone |
| `net::TcpStream` | `connect(port).await`, `local_addr()` | A `u16` port selects the loopback endpoint |
| `io::AsyncReadExt` | `read(&mut buf).await` | Borrow a fixed array. Zero bytes means EOF for a nonempty buffer |
| `io::AsyncWriteExt` | `write_all(&buf, len).await` | Send a checked prefix. Cancellation can leave some bytes sent |

Pass zero to `TcpListener::bind` to request an available port. The resulting
`local_addr()` gives a `SocketAddr` with `ip()` and `port()`. See the
[echo server](examples/echo/main.rt) for four workers sharing a listener.
The original `bind_loopback` (synchronous), `connect_loopback` and `local_port`
remain available, as do the root `Runtime` and `block_on` shortcuts.

Implement `io::AsyncRead::poll_read` or `io::AsyncWrite::poll_write` to get
the extension methods on other types. Both borrow the stream exclusively.
The [short writer test](tests/smoke/main.rt) demonstrates a writer that
accepts one byte each turn.

## Build and test

Use Linux, Bash, GNU utilities, Python 3.10+, Git, Rustup and a C build
toolchain. The build uses AnTT from the pinned Rattle checkout. On ARM Linux
install `qemu-x86_64-static` or `qemu-x86_64` to run the guests. Keep checkout
paths free of whitespace.

From the Rokio checkout, with space for a sibling Rattle checkout, run

```bash
git clone https://github.com/anthropics/rattle.git ../rattle
git -C ../rattle checkout --detach 3237c1496bb7566637d2bacf51c67d8c984d4e56
rustup toolchain install nightly-2026-08-15 --profile minimal
(cd ../rattle/antt && cargo +nightly-2026-08-15 build --locked --release -p antt \
    --config profile.release.lto=false --config profile.release.codegen-units=16)

for target in model smoke net echo; do
    python3 tools/build.py --rattle ../rattle "$target" || exit 1
done
python3 tests/run.py
```

The test runner checks completion and cancellation order, duplicate wakes,
timers, successful and refused connections, concurrent clients, backpressure,
half-close, reset and descriptor reuse. The tests use ephemeral loopback ports.
The echo server prints its chosen port on the first line. To run it manually,
start `build/echo` on x86-64 or `qemu-x86_64-static -cpu max build/echo` on ARM,
then use `nc 127.0.0.1 PORT` in another terminal.

To compile your own application, put the entry point in its own directory
and use `python3 tools/build.py --rattle ../rattle path/to/main.rt`. The
result is `build/app`. Stage 0 scans sibling `.rt` files as modules.

Add independent libraries in dependency order using `--crate name=path/to/lib.rt` or `--crate name,earlier_dependency=path/to/lib.rt`. The application sees all listed crates. Use `--out build/app` to choose the output path.

## What is checked

The [AnTT model](model/src/Lib.antt) proves that a completed task receives
zero more polls for any sequence of turns, that I/O wakeups match their
descriptor, and that the timer and timeout bounds hold in the model.
The model is checked separately. There is no machine-checked connection
between those theorems and the executable.

The [build tool](tools/build.py) uses Rattle's [Stage 0 reference compiler](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle/reference/stage0).
In a temporary copy it exposes existing Linux syscall names to the reference
front end. The upstream checkout stays untouched. Every application gets
a fresh build directory, and skipped items, stubs and uncompiled bodies
fail the build. Stage 0 requires `--unproved`. It does not check borrows
or establish the contracts in the Rattle source.

The [bootstrap core](bootstrap/core/lib.rt) supplies a minimal future ABI
and one wait request per task. This limits interoperability with standard
library futures. The driver scans the group once per turn, processes one
epoll event at a time and has no detached tasks, work stealing, external
wakers or dynamic spawning. [rokio-postgres](https://github.com/KiwiPopLLC/rokio-postgres)
is a separate client project.
