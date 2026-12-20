# Rokio

> **Developer preview · v0.1.0-preview.1** · [Install the libraries](https://github.com/KiwiPopLLC/raxum/tree/main/docs) · [Verification](CHANGELOG.md) · [Contribute](CONTRIBUTING.md) · [Security](SECURITY.md) · [Apache-2.0](LICENSE)

Rokio is an async runtime for [Rattle](https://github.com/anthropics/rattle).
Its first use case is a loopback TCP server that keeps serving other clients
while one is idle or slow to read.

**Experimental.** Use trusted local inputs on x86-64 Linux. The reference
compiler produces an unproved executable. This build has no production
safety guarantees.

## Using the standard core

Use [crates-standard](crates-standard) with a sibling checkout of Rattle
at `3237c1496` to link Rokio with libraries that use the standard core,
including Ravel JSON. Select both `core` and `os` from that manifest and
pass `--library-crates core,os`. The default manifests still use the
standalone bootstrap core. Application futures built with the standard
core import `core::task::{Context, Poll}` and call `cx.waker().wake_by_ref()`.

The standard adapter saves a wait for each nested poll on the driver
thread. Self-wakes request another turn. The first clone of a task's
waker allocates a nonblocking eventfd. Each clone owns a duplicate, so
waking after cancellation cannot reach a freed frame. Close clones by
dropping them. Cloning is infallible in the core API and panics if the
process runs out of descriptors. A task that exported a waker reserves
one of the 16 descriptor interests until completion. Keep one driver per
thread. The adapter and OS interactions are outside the focused proofs.

## A scoped runtime

```rattle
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
  can borrow stack data because it never outlives its scope. Choose this group before
  the runtime starts. Use `rokio::spawn` for tasks created while running.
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

## Spawning from a running task

```rattle
use rokio::task::{JoinError, JoinHandle};

async fn child() -> u32 {
    rokio::task::yield_now().await;
    42
}

async fn parent() -> Result<u32, JoinError> {
    let handle: JoinHandle<u32> = rokio::spawn(child());
    handle.await
}
```

- `rokio::spawn` and `rokio::task::spawn` enqueue a future without polling
  it inline. Different future and output types share the same queue. Both
  must be `'static` and implement `Drop`. Use owned values in these tasks.
- Dropping a handle detaches the task. Awaiting `&mut handle` lets a caller
  race a join against a timeout and retain the handle. `abort()` requests
  cancellation at the next scheduling opportunity. An `abort_handle()`
  can request cancellation independently. Both handles expose `id()` and
  `is_finished()`. A finished task keeps its result even after an abort.
- `run()` also drains detached tasks and their children. `block_on` drops
  pending tasks when the root completes. A handle that survives shutdown
  can still deliver a completed result or report `JoinError::is_cancelled()`.
- Each dynamic task uses a page-rounded mapping for its pinned frame and
  one event descriptor. The last handle can outlive the frame and retains
  this mapping. Join errors expose `raw_os_error()` for setup failures,
  including `-6` outside the running driver. Nested runtime entry returns
  `-35`. Each OS thread supports one active driver. There is no
  panic unwinding. Driver-local handles cannot cross threads.

### Running async jobs across threads

`unsafe { runtime::MultiThread::new(count, factory) }` starts 1–16
worker threads with independent task queues, epoll drivers and timers.
The factory is a function pointer taking a u64 and returning a static
future with u64 output. For example, see [the worker tests](tests/workers.rt).
Call `pool.spawn(input)` to enqueue a job round-robin. On success, await
the returned handle for `Result<u64, isize>`. Each worker checks its own
queue first, then steals queued jobs from the other workers in rotating
order. An idle worker waits on all open queues. A single packet read
claims the input and its reply descriptor together.

The worker that claims a job constructs and pins its future locally. It
can start other jobs while earlier jobs await I/O. Started futures and
nested `task::spawn` jobs remain on that worker. With N workers the pool
uses N sending descriptors and N² queue readers, plus driver and reply
descriptors. Setup temporarily needs another N queue readers.

**Safety** The bootstrap core cannot check Send or Sync. The factory and
its tasks must support concurrent execution on independent threads.
Never transfer driver-local state or handles between workers.
A submission uses a private reply socket pair. A full worker queue
returns -11. Dropping a handle detaches the job. Dropping the pool
closes submission sockets and lets the drivers drain accepted work.
Await all handles before process exit if completion matters.

### Joining a group

```rattle
use core::Option::Some;
use rokio::task::JoinSet;

async fn square(n: u32) -> u32 { n * n }

async fn total() -> Result<u32, isize> {
    let mut tasks = JoinSet::new();
    if let Err(e) = tasks.spawn(square(2)) { return Err(e); }
    if let Err(e) = tasks.spawn(square(3)) { return Err(e); }
    let mut sum = 0u32;
    while let Some(result) = tasks.join_next().await {
        match result { Ok(n) => sum += n, Err(e) => return Err(e.raw_os_error()) }
    }
    Ok(sum)
}
```

A `task::JoinSet<T>` owns up to 16 tasks with a common output type, the
current driver's wait-set limit. Task types may differ. `spawn` returns
`Result<AbortHandle, isize>`. A full set rejects a new task with `-28`.
Each queued or completed task counts toward `len()` until it is collected.

`join_next` and `join_next_with_id` deliver completions in driver order.
Canceling either pending wait leaves the collection intact. Use
`try_join_next` or `try_join_next_with_id` for a nonblocking check.
`abort_all` requests cancellation and keeps results available. `shutdown`
also waits and discards the results. `detach_all` relinquishes ownership.
Dropping the set requests cancellation of any tasks still in it.

## Porting Tokio code

Use the same module and method names as [Tokio](https://docs.rs/tokio/latest/tokio/).
The [TCP test](tests/net/main.rt) uses these paths together.

| Import from Rokio | Operations | Current Rattle behavior |
| --- | --- | --- |
| `runtime::Runtime` | `new`, `spawn`, `block_on` | Scoped groups with a single driver thread |
| `task::spawn` | `spawn(future)`, `JoinHandle`, `AbortHandle`, `JoinError` | Runtime-owned tasks on the current thread |
| `task::yield_now` | `yield_now().await` | Yield for one turn |
| `time::sleep` | `sleep(ms).await` | A `Duration` or a `u32` count of milliseconds |
| `net::TcpListener` | `bind(port).await`, `local_addr()`, `accept().await` | Numeric IPv4 or IPv6. Accept returns the stream alone |
| `net::TcpStream` | `connect(port).await`, `local_addr()` | A `u16` port selects the loopback endpoint |
| `net::TcpSocket` | `new_v4`, `new_v6`, `bind`, `listen`, `connect` | Configure options before connecting or listening |
| `net::UdpSocket` | `bind`, `connect`, `recv_from`, `send_to`, `recv`, `send`, `peek` | Each operation handles one datagram |
| `io::AsyncReadExt` | `read`, `read_exact`, `take`, `chain` | Borrow a fixed array or compose owned readers |
| `io::AsyncWriteExt` | `write`, `write_all`, `flush`, `shutdown` | Use an explicit length for the borrowed array prefix |

Pass a `u16` for IPv4 loopback or use `SocketAddr::new([127u8, 0, 0, 1], port)`
for a numeric IPv4 address. All examples and tests stay on loopback. For IPv6, use
`SocketAddr::new_v6(bytes, port, scope_id)` with 16 network-order address
bytes. TCP and UDP select the address family automatically. For an
unconnected socket use `TcpSocket::new_v6()`. Inspect `is_ipv6()`,
`ipv6()` and `scope_id()` before reading a peer. The legacy `ip()`
returns four zero bytes on IPv6. Use `same_endpoint` for comparisons.
`TcpStream::as_raw_fd` borrows the descriptor number for foreign APIs.
Keep the stream alive and leave ownership and nonblocking mode intact.
Pass zero to `TcpListener::bind` to request an available port. The resulting
`local_addr()` gives a `SocketAddr` with `ip()` and `port()`. See the
[echo server](examples/echo/main.rt) for four workers sharing a listener.
The original `bind_loopback` (synchronous), `connect_loopback` and `local_port`
remain available, as do the root `Runtime` and `block_on` shortcuts.

Implement `io::AsyncRead::poll_read` or `io::AsyncWrite::poll_write` to get
the extension methods on other types. Both borrow the stream exclusively.
The [short writer test](tests/smoke/main.rt) demonstrates a writer that
accepts one byte each turn.

### DNS and blocking work

`net::lookup_host(b"db.example", 5432, resolver).await` accepts an explicit
IPv4 or IPv6 DNS server as a `SocketAddr`. It returns the first direct A record with
the requested port. Use `lookup_host_v6` for AAAA. Wrap it in `time::timeout` for a deadline. Cancellation
closes the connected UDP socket. Use a trusted resolver. DNS is unauthenticated.
ASCII hostnames may contain up to 253 bytes, with 1–63 bytes per label and
no final dot. Errors include invalid name (-22), absent answer (-2),
truncation or packets above 512 bytes (-90), mismatched replies (-71)
and unsupported first record such as a CNAME (-95). There is no search
list, system resolver discovery, cache, retry or TCP fallback.

`unsafe { task::spawn_blocking(work, input) }` starts one dedicated OS thread
and returns `Result<BlockingTask, isize>`. The function pointer takes and
returns a u64. Await the handle for `Result<u64, isize>`. Each job uses
a page for launch data and a private socket pair for completion. Limit
parallelism at the caller. Dropping the handle closes the receiver and
detaches the worker. The worker may finish after the runtime exits.

**Safety** The callback must be thread-safe and cannot use driver state,
including Rokio tasks, channels, locks or the runtime. Pass owned numeric
values. Use `MultiThread` for jobs that need their own async driver.

For owned records and typed errors, use
`unsafe { task::spawn_blocking_owned(work, input) }`. A function
`fn(I) -> O` yields an `OwnedBlockingTask<I, O>`. Awaiting it returns
`Result<O, isize>`, preserving a nested application result separately
from an OS failure. Both types must implement `Drop` and be `'static`.

**Safety** The caller must also guarantee that both values and their
destructors can move between threads and run on either one. The bootstrap
core cannot enforce this. Never pass driver-local handles or borrowed
state. Dropping the handle detaches the job. An unread result is destroyed
by the last owner. The mapping holds both values and is rounded up to
whole pages. Alignment above 4096 fails with `-EOVERFLOW`. Leave stack
space on both threads for the values passed by move.

The [blocking tests](tests/blocking.rt) cover a multi-page input, a typed
error, and destructor delivery with an abandoned handle. The focused
`task-owned-fits` check covers the size and alignment decision. Atomic
ownership, thread scheduling and user destructors remain outside the proof.

### Graceful shutdown on Linux

Call `signal::shutdown()` synchronously before starting any threads. It
returns a listener for SIGINT and SIGTERM. Await `listener.recv()` to get
`SignalKind::Interrupt` or `SignalKind::Terminate`. For just one signal,
pass its kind to `signal::signal(kind)`. The convenience future
`signal::ctrl_c().await` listens for SIGINT starting on its first poll.
Errors are negative Linux codes.

A nonblocking signalfd consumes pending signals without a signal handler.
Cancel a pending receive and reuse the same listener. Signals can coalesce,
and multiple listeners for the same signal compete for a single delivery.
Registration blocks these signals on the calling thread and future child
threads. Threads already running can still receive the default action.
**Closing the listener leaves the mask blocked** for the lifetime of the
thread. Register once at application startup and retain the listener.

The [signal test](tests/signal.rt) times out a pending receive. Pass `y`
on stdin to enable a live test. On each output marker `I`, `T`, `C`, send
the test process SIGINT, SIGTERM, SIGINT respectively. The focused AnTT
check `signal-supported` covers the allowed masks. Kernel delivery and
interaction with foreign threads are outside the proof.

### Filesystem operations

`fs::read(path, &mut bytes).await` returns the number of bytes in a whole
file. A file larger than the array returns `-EFBIG`. Use
`fs::write(path, &bytes, len)` to create or truncate, `append` to extend,
and `create_new` for exclusive creation. Also available are `try_exists`,
`create_dir`, `remove_dir`, `remove_file`, `rename`, `hard_link` and
`symlink`. Each path is a byte array of up to 4,095 bytes without NUL.

`read_to_string(path, &mut bytes)` checks the complete file for UTF-8
and returns the length of the valid prefix on success. Ignore the buffer on
failure. Match `TextError::Io(code)` or `TextError::InvalidUtf8 { valid_up_to }`
to distinguish a signed OS error from the first invalid sequence.

`read_dir(path).await` opens a directory. Call `dir.next_entry().await`
until `Ok(None)`. Each entry owns its raw name. Use the first `len()`
bytes of `file_name()` without assuming UTF-8. Names longer than 255
bytes return `-ENAMETOOLONG`. The `file_type()` hint may be
`EntryType::Unknown`. Dot and dot-dot are skipped. Order and concurrent
changes follow the filesystem. Each 4 KiB refill owns the directory
descriptor on one blocking worker. Cancelling a pending receive retains
the refill for the next call. Drop the iterator to abandon the traversal.

`remove_dir_all(path)` walks up to 64 directory levels using file
descriptors. A symlink at the root or inside the tree is unlinked without
following its target. Ancestors of the supplied path must be trusted.
Ordinary file roots fail with `-ENOTDIR`, missing roots with `-ENOENT`.
The operation rejects the filesystem root and final `.` or `..` components.
Changes are not atomic. A depth error (`-ELOOP`), concurrent rename, or
other failure can leave a partially removed tree. See [the filesystem
tests](tests/fs.rt). Focused AnTT checks cover the directory record size
predicate and UTF-8 continuation byte range. Traversal and syscalls are
outside these checks.

Each call starts a dedicated thread with its own inputs and a Unix socket
pair for the result. Limit concurrent calls and keep buffers small enough
for the async task's stack. Canceling the future closes the receiving
socket. A launched job can finish after cancellation, including modifications
to files. Use these helpers for regular files in trusted directories.
Successful writes do not imply durable storage.

#### Open files

`fs::File::open` opens for reading. `File::create` opens for writing and
truncates. `File::create_new` opens for reading and writing with exclusive
creation. For other combinations use `File::options()` or
`fs::OpenOptions::new()`. Each handle keeps one dedicated thread, a
control socket pair and a private 4 KiB transfer buffer. Limit the number
of concurrent handles. Use regular files on Linux x86-64.

```rattle
use rokio::fs::File;
use rokio::io::{AsyncReadExt, AsyncWriteExt, SeekFrom};

async fn update() -> Result<u64, isize> {
    let mut options = File::options();
    let mut file = match options.read(true).write(true).open(b"counter.bin").await {
        Ok(f) => f, Err(e) => return Err(e),
    };
    if let Err(e) = file.seek(SeekFrom::End(0)).await { return Err(e); }
    if let Err(e) = file.write_u64_le(42).await { return Err(e); }
    if let Err(e) = file.sync_data().await { return Err(e); }
    if let Err(e) = file.seek(SeekFrom::End(-8)).await { return Err(e); }
    file.read_u64_le().await
}
```

Each successful write can leave one accepted chunk in flight. Await
`flush` to observe delayed write errors, `sync_data` or `sync_all` for
disk synchronization, and `close` to observe close errors. Shutdown
flushes. Drop disconnects the worker without waiting. A canceled open,
write or truncation may still modify the file. A canceled pending read
leaves the logical position intact. The next read can use a smaller
buffer. Seek and `stream_position` drain any earlier operation.
`set_len` preserves the position.

`file.metadata()` follows the open descriptor across rename and unlink.
`fs::metadata(&path)` follows a symlink and `fs::symlink_metadata(&path)`
inspects the link itself. The result exposes byte length, file kind,
mode and inode. See the [file tests](tests/fs.rt).

### Inline concurrency

```rattle
use rokio::net::TcpListener;

async fn incoming(first: &TcpListener, second: &TcpListener) -> bool {
    rokio::select! {
        biased;
        connection = first.accept() => match connection { Ok(_) => true, Err(_) => false },
        _ = second.accept() => false,
    }
}
```

- `rokio::join!(a, b, ...)` polls the futures in declaration order. Each result
  stays in the task while the other branch finishes. The tuple is returned
  in argument order. Completed frames drop in place.
- `rokio::try_join!(a, b, ...)` accepts results with the same error type.
  The first observed error cancels the other branch and drops cached values.
- `rokio::select!` accepts two or more branches with identifiers or `_`. It uses
  a clock sample to pick the first poll order. `biased;` always starts with
  the first branch. There is no starvation guarantee. Losing futures drop
  before the handler runs. A partial I/O operation may already have side effects.

These macros await inline. To compose a future before awaiting it, use
`future::join(a, b)`, `future::try_join(a, b)` or
`future::select(a, b, biased)`. Selection returns `future::Either`.
A combined wait supports up to 16 distinct descriptors and the earliest
live deadline. Exceeding that limit returns `-28` from the runtime.
Macros compose pairs recursively on one driver. Selection without
`biased;` samples each pair separately, so the probability of winning
can differ by position. Guards and refutable patterns are unsupported.

### Synchronization

```rattle
use rokio::sync::Mutex;

async fn increment(counter: &Mutex<u32>) -> bool {
    let mut guard = match counter.lock().await { Ok(g) => g, Err(_) => return false };
    *guard += 1;
    true
}
```

`sync::Semaphore` serves requests in FIFO order. Use `acquire`,
`acquire_many`, `try_acquire`, or `try_acquire_many`. Dropping a permit
returns its count. Use `split` to divide it or `forget` to retire it.
`add_permits`, `forget_permits` and `available_permits` manage free
capacity. `close` wakes waiters and rejects further acquisitions.
Canceling a pending acquisition removes its queue entry.

`sync::Mutex` exposes `lock` and `try_lock`. `sync::RwLock` exposes
`read`, `write`, `try_read`, `try_write` and `with_max_readers`. A writer
waits for every permit. Subsequent readers queue behind it. Guards borrow
the lock, dereference to the protected value and release on drop. Exclusive
access to a lock also supports `get_mut` and `into_inner`.

`sync::OnceCell::<T>::new()` creates an empty cell. Pass an unpolled
future to `cell.get_or_init(load())` or `cell.get_or_try_init(try_load())`.
Only one initializer runs at a time. Waiters borrow its result. If the
initializer fails or is cancelled, a waiter can initialize the cell.
`once_cell::InitError` distinguishes acquisition failures from application
errors. An initializer must never await initialization of its own cell.

`get()` borrows the stored value without waiting. `set(value)` returns
the original value on contention or duplicate initialization. Use
`get_mut()` or `take()` under an exclusive borrow, or consume the cell
with `into_inner()`. See the [cancellation and retry tests](tests/sync/once.rt).
The focused synchronization proofs do not cover cell initialization.

Use these types only on the single driver thread. Each lock or semaphore
owns a nonblocking Linux eventfd. Constructors return a signed OS error
on failure. Each queue allows 32 outstanding waiters. A semaphore holds
at most 2,147,483,647 permits, including those currently held. Oversized
acquisitions or a full queue yield `AcquireError::Capacity`. The
[tests](tests/sync/main.rt) exercise closing, cancellation at the queue
head, permit accounting, mutual exclusion across yields and writer order.

### Notifications and barriers

`sync::Notify::new()` creates a single-driver notifier. Await
`notify.notified()` for `Result<(), isize>`. Use `notify_one()` for the
oldest registered waiter and `notify_last()` for the newest. When none
are waiting, repeated single wakes store one permit. Dropping a waiter
with an assigned single wake forwards it. `notify_waiters()` broadcasts
to all existing futures, even before their first poll, and stores no
new permit. Each send returns a signed OS error on failure.

Call `enable()` on a mutable notification future to register before
checking shared state. `Ok(true)` means the wake has already been
consumed. Up to 16 registered futures hold one eventfd each until they
complete or are canceled. An additional registration returns `-28`.

`sync::Barrier::new(n)` supports up to 16 participants on one driver.
Zero acts as one. Await `wait()` and check `is_leader()` on the successful
result. The last arrival releases the group and leads that round.
Canceling a pending arrival withdraws it. The next round starts
immediately. See the [synchronization tests](tests/sync/notify.rt).

The focused theorem and typing checks for `sync-notify-position` and
`sync-notify-participants` cover scan direction, index bounds and the
zero-participant rule. Wake delivery and cancellation are tested separately.

### Channels

Use `channel` for caller-owned storage in all four channel families. A channel borrows
the storage exclusively until all endpoints are dropped. Storage can
then be reused. Constructors return `Result` because each channel needs
nonblocking event descriptors. See the [multi-producer](tests/channels/main.rt)
and [one-shot](tests/channels/oneshot.rt) tests.

```rattle
use rokio::sync::mpsc::{Storage, channel};

async fn deliver() -> bool {
    let mut storage = Storage::<u32, 4>::new();
    let (tx, mut rx) = match channel(&mut storage) { Ok(c) => c, Err(_) => return false };
    if let Err(_) = tx.send(42).await { return false; }
    match rx.recv().await { Ok(42) => true, _ => false }
}
```

- `sync::mpsc` uses a fixed ring of owned values, including non-copyable payloads. Clone a sender to
  add a producer. `send` waits for space and `try_send` returns the value
  on failure. `recv` waits for an item and `try_recv` reports `Empty`
  when senders are still live. On `close`, new sends fail and blocked
  senders wake. Buffered messages remain available until drained, then
  reads report `Disconnected`. Dropping the last sender also lets the
  receiver drain. Cancellation while waiting drops a pending send's
  value and leaves an unread message in place for a pending receive.
- `reserve().await` and `try_reserve()` return a borrowed permit. Dropping
  it releases the slot. `permit.send(value)` commits without waiting, even
  after an explicit receiver close. The receiver waits for held permits
  before reporting disconnection. Dropping it releases buffered values.
  Use `recv_many(&mut slots, limit)` to wait for one message and then take
  available messages up to the limit. It overwrites the returned prefix.
  Senders can await `closed()` and inspect `strong_count` and `same_channel`.
- `sync::oneshot` transports one owned value, including non-copyable
  values with a destructor. Use `oneshot::Storage::<T>::new()` and
  `oneshot::channel(&mut storage)`. `send(value)` consumes the sender
  synchronously. Await the receiver directly, or use `try_recv`. The
  sender can await `closed()` or call `is_closed()`. Closing the receiver
  preserves a previously sent message. Dropping it releases unread data.

### Channels for spawned tasks

Pass owned endpoints into `rokio::spawn` or `JoinSet::spawn` using the
same sender and receiver methods as scoped channels.

```rattle
use rokio::sync::oneshot;

async fn answer(tx: oneshot::Sender<'static, u32>) {
    tx.send(42);
}

async fn request() -> bool {
    let (tx, rx) = match oneshot::owned_channel::<u32>() {
        Ok(pair) => pair, Err(_) => return false,
    };
    let task = rokio::spawn(answer(tx));
    match rx.await { Ok(42) => true, _ => false }
}
```

The four constructors are `oneshot::owned_channel::<T>()`,
`mpsc::owned_channel::<T, N>()`, `watch::owned_channel(initial)` and
`broadcast::owned_channel::<T, N>()`. Their endpoints can outlive the
creator and require `'static` payloads. All operations stay on the one
driver thread. The channel occupies one page-rounded mapping in addition
to the event descriptors. Clones share the allocation. A weak broadcast
sender retains that mapping without keeping the sending side open. The
last handle drops the contents and releases the mapping. Allocation
errors include `-12` for unavailable memory and `-75` for unsupported
alignment or size.

The [owned channel tests](tests/owned/main.rt) move endpoints across
spawned tasks, cancel suspended receivers, drop nested unread messages
and exercise weak handles after all senders close.

### Watch and broadcast

```rattle
use rokio::sync::watch;

async fn update() -> bool {
    let mut storage = watch::Storage::<u32>::new();
    let (tx, mut rx) = match watch::channel(&mut storage, 0u32) {
        Ok(pair) => pair, Err(_) => return false,
    };
    if let Err(_) = tx.send(42) { return false; }
    if let Err(_) = rx.changed().await { return false; }
    *rx.borrow() == 42
}
```

- [Watch](tests/channels/watch.rt) keeps the latest value. Each receiver
  starts with the current version marked seen. Cloning a receiver copies
  its seen state. `borrow()` gives an owned `Ref<T>` snapshot and leaves
  the flag alone. `borrow_and_update()` clears it. Use `mark_changed`,
  `mark_unchanged`, `has_changed`, `changed().await` or
  `wait_for(predicate).await` to control delivery. On sender closure
  `has_changed` returns an error immediately. `changed` can still observe
  one final unread update.
- `send` returns the unsent value when no receiver exists. `send_replace`
  updates regardless and returns the previous value. `send_modify` always
  notifies. `send_if_modified` stores the result and wakes receivers only
  if the callback returns true. Callbacks are synchronous function
  pointers and operate on copies.
- [Broadcast](tests/channels/broadcast.rt) uses
  `broadcast::Storage::<T, N>::new()` and
  `broadcast::channel(&mut storage)`. `send` reports the receiver count.
  Each receiver reads in order with `recv().await` or `try_recv()`.
  Use `blocking_recv` outside the runtime. A late `subscribe` or
  `resubscribe` starts at the next send. The ring holds exactly N values.
  If a receiver falls behind, the next read reports `Lagged(skipped)`
  and positions it at the oldest retained value. Its `len()` includes
  skipped values until then. The sender's `len()` counts retained values
  owed to any reader. The unread count saturates at the maximum `usize`.
- Broadcast senders support `downgrade` and `WeakSender::upgrade`.
  Weak handles keep the storage borrowed. Once all strong handles are
  gone, upgrade returns `None` and readers may drain the ring.
- Both modules accept `Copy + Drop` payloads. `Sender::new` starts
  without receivers. Use `subscribe` on a sender to add one. A sender
  can await `closed()` and later accept new subscriptions. Each channel
  owns one closure eventfd and one eventfd per receiver. Up to 16
  receivers may coexist. Creating a receiver returns a signed OS error
  on failure, including `-28` at the limit. Zero ring capacity returns
  `-22`. Canceling a pending `changed` or `recv` leaves the next update
  available.

### Stream I/O

```rattle
use rokio::io::{AsyncReadExt, copy, repeat, sink};

async fn example() -> Result<u64, isize> {
    let mut source = repeat(42).take(16384);
    let mut destination = sink();
    copy(&mut source, &mut destination).await
}
```

`read` returns zero at EOF for a nonempty buffer. `read_exact` fills the
array, returns the size on success and reports early EOF as `-61`
(ENODATA). The destination may already contain a prefix on cancellation
or error. `take(limit)` stops at the byte limit without consuming the next
byte. `chain(next)` advances to the next reader on EOF. A custom reader
can implement `poll_read_range` for bulk reads into part of an array. Its
default falls back to a single byte for subranges.

`write` permits a short write. `write_all` retries until the checked
prefix has been sent and reports a stalled zero-byte write as `-32`.
Cancellation can leave a prefix sent. Unbuffered writers default to a
no-op flush and shutdown delegates to flush. TCP shutdown sends a FIN
on the write half. `io::copy` uses an 8 KiB buffer, yields between chunks,
and flushes at EOF. Canceling a copy can lose buffered bytes. `io::empty`,
`repeat` and `sink` supply in-memory sources and a discard writer.

### Buffered and numeric I/O

Wrap a stream with `io::BufReader::<_, 4096>::new(stream)`. Await
`fill_buf()` for the available count, inspect the half-open range
returned by `buffer()` as `(data, start, end)`, then call `consume(n)`.
Zero available bytes after a successful fill means EOF. A zero-capacity
reader forwards ordinary reads and returns `-22` from `fill_buf`.

`read_until(delimiter, &mut out, &mut used)` appends through the delimiter
and returns the number appended. `read_line` uses LF and returns raw bytes.
Both preserve the count on cancellation and leave the first byte beyond
a full destination unread on `-28`. Use `skip_until` to discard bytes.
With `io::BufWriter<W, B>`, await `flush` or `shutdown` before extracting
the stream. A canceled flush retains the unsent suffix for retry. Dropping
either wrapper or calling `into_inner` discards any buffered data.

`AsyncReadExt` and `AsyncWriteExt` cover signed and unsigned 8 through
128-bit integers and IEEE f32 and f64. Multi-byte methods use big endian
by default. Pair `write_i32_le` with `read_i32_le` for little endian.
Canceling a numeric operation can consume or send part of the value.
See the [short I/O and cancellation tests](tests/io/buffered.rt).

### In-memory streams and relays

`io::simplex::<N>()` returns a reader and a writer with room for N bytes.
`io::duplex::<N>()` returns two streams with that much space in each
direction. Both constructors are fallible and reject zero capacity with
`-22`. A pipe owns a page-backed ring and uses Linux event descriptors
for wakeups. Keep the endpoints on the same driver. Use `into_split()` to
move the halves of a duplex stream to separate tasks on that driver.

A full pipe parks the writer. Dropping the reader wakes it with `-32`.
After writer shutdown or drop, reads drain queued bytes before EOF.
Canceling a pending single read or write leaves the queue unchanged.

`io::copy_bidirectional(&mut a, &mut b).await` returns the two byte counts
in A-to-B and B-to-A order. Each direction flushes after a chunk and
shuts down its destination on EOF while the reverse side continues.
The default uses 8192 bytes per direction. Use
`copy_bidirectional_with_sizes::<_, _, 512, 1024>` to change those
capacities. Cancellation or the first I/O error can discard unsent bytes.
See the [pipe tests](tests/io/duplex.rt) and [socket relay](tests/sockets/unix.rt).

### Sockets

`SocketAddr::parse(b"[fe80::1%2]:5432")` accepts bracketed IPv6 with an
optional numeric scope or an IPv4 address with a port. Use
`SocketAddr::parse_ip(&bytes, len, port)` for a bare address, including
IPv4-mapped IPv6. Errors report a byte offset. Neither method does DNS.

`TcpStream` and `UdpSocket` expose `peer_addr`, `readable`, `writable`
and `peek`. Readiness is a hint. The next operation can still return
`-EAGAIN`. Try `try_read` or `try_write` on TCP and `try_recv_from`,
`try_send_to`, `try_recv` or `try_send` on UDP to avoid waiting. A TCP
`shutdown().await` closes the write direction only.

Datagrams use explicit byte counts. Zero bytes is a valid UDP message.
A short receive buffer discards the excess unless the call peeks.
Use `peek_from` to inspect the sender before consuming a message.
See the [socket tests](tests/sockets/main.rt) for examples of changing
TTL, TCP_NODELAY, reuse and buffer settings before or after binding.

### Unix sockets and stream halves

`UnixListener::bind(path)`, `UnixStream::connect(path).await` and
`UnixDatagram::bind(path)` take byte arrays. A leading zero selects a
Linux abstract name up to 108 bytes including that zero. Pathnames take
up to 107 bytes without a terminator. The caller removes filesystem
entries. A full stream backlog can return `-EAGAIN`. Use `pair()` on
either stream or datagram sockets for unnamed local communication.
See the [socket tests](tests/sockets/unix.rt) for address handling and cancellation.

TCP and Unix streams support borrowed `split()` and owned `into_split()`.
The owned form duplicates a descriptor and can fail. Dropping the owned
writer shuts down the write side while the reader can still receive.
Borrowed halves leave the stream open when their borrows end.

## Clocks and deadlines

```rattle
use rokio::time::{Duration, timeout};
use rokio::net::TcpStream;

async fn read_byte(stream: &mut TcpStream, buf: &mut [u8; 1]) -> Result<usize, isize> {
    match timeout(Duration::from_millis(250), stream.read(buf)).await {
        Ok(result) => result,
        Err(_) => Err(-110),
    }
}
```

- `Instant::now()` uses the monotonic clock. Use `checked_add` for an absolute
  deadline, `duration_since` for a saturating difference or `elapsed()` for
  elapsed time. The clock stores nanoseconds. `Duration::from_millis` and
  `from_secs` saturate at the largest finite timestamp. An unrepresentable
  deadline fails the runtime with `-EOVERFLOW`.
- `sleep_until` accepts an absolute deadline. Inspect a sleep with `deadline`
  or `is_elapsed`, and reschedule with `reset`.
- `timeout` and `timeout_at` return the inner result in `Ok` or
  `Err(time::error::Elapsed {})`. An immediately ready operation wins a tie.
  A timeout can interrupt a pending read or accept. It cannot preempt code
  inside a poll. Dropping the wrapper cancels the inner future in place.
  Expiry of a shared accept restores other workers' I/O registrations.
- `interval` ticks immediately. `interval_at` starts at the supplied instant.
  Each `tick().await` returns its scheduled instant. Missed ticks default
  to `Burst`. Select `Delay` or `Skip` via `set_missed_tick_behavior`.
  A zero period causes `-EINVAL` on polling. Canceling a pending tick leaves
  its deadline unchanged. Use `reset`, `reset_at`, `reset_after` or
  `reset_immediately` to move that deadline.

For deterministic tests call `time::pause()` on the driver thread. When
nothing is runnable, the driver polls for ready I/O without blocking,
then advances to the earliest finite timer if no event was available.
With no deadlines a descriptor wait still blocks normally. A continuously
runnable task prevents automatic advancement. Use
`time::advance(Duration::from_secs(60)).await` to advance explicitly and
yield once. Only the current thread sees this virtual clock. Avoid comparing
instants from threads with different clocks or racing virtual deadlines
against external services.

`time::resume()` restores the normal rate from the current virtual instant.
The offset persists across runtime calls on that thread. Check
`time::is_paused()` before changing modes. Pausing twice, resuming an
active clock or advancing it while active returns `-EINVAL`. A jump beyond
the finite range returns `-EOVERFLOW` without changing the clock.

See the [time tests](tests/time/main.rt) for nested deadlines, cancellation,
virtual time and stream reuse. The focused `time-can_advance` theorem checks
the overflow decision. It does not establish timer delivery or driver fairness.

## Build and test

### Compiler setup

Use the [self-hosted Rattle compiler at 3237c1496](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source) on `PATH`. The [crates](crates) manifest uses the minimal core and Linux syscall declarations in `bootstrap/`. The self-hosted compiler already recognizes those syscall names.

Run from the repository root in Bash. The executable targets x86-64 Linux.

```bash
manifest=crates
mapfile -t inputs < <(sed 's/ /=/; s/ /,/g' "$manifest")
rattle build --unproved --library-crates core,os --crate-name app --output ./test-app "${inputs[@]}"
```

Run `./test-app` on x86-64 Linux or `qemu-x86_64-static -cpu max ./test-app` on ARM64 Linux. A successful test exits with zero. This build skips proofs. Use trusted local inputs only.

The bootstrap core also exposes the loader's immutable NUL-separated
argument and environment bytes as `core::process::arguments()` and
`core::process::variables()`. These are the initial process strings.
The accessors use the `inputs` intrinsic. `len()` counts all bytes
including terminators and `byte(index)` returns zero outside the region.
No additional system calls are needed.

### Test programs

Set `manifest` to the desired test file before building.

| Manifest | Program |
| --- | --- |
| [crates](crates) | Scheduler, cancellation, partial writes and drop order. Expect `DFD` |
| [crates-join-set](crates-join-set) | Completion order and IDs, capacity, timeout, detach and shutdown |
| [crates-inputs](crates-inputs) | Loader block bounds. Also run with `ROKIO_CHECK=one=two` and arguments `"two words" "" end` |
| [crates-spawn](crates-spawn) | Nested spawning, detachment, result ownership, abort and shutdown |
| [crates-time](crates-time) | Intervals, nested deadlines and shared acceptors |
| [crates-owned](crates-owned) | Spawned producers and consumers, shutdown and owned channel cleanup |
| [crates-channels](crates-channels) | Bounded queues, one-shot ownership, watch updates, broadcast lag and closure |
| [crates-sync](crates-sync) | Notification order, barrier reuse, semaphore queues and scoped lock guards |
| [crates-join](crates-join) | Inline joins, error propagation, polling order and owned result cleanup |
| [crates-select](crates-select) | Simultaneous socket waits, deadlines and reuse of canceled acceptors |
| [crates-fs](crates-fs) | Whole-file operations, file handles, seeking, cancellation, metadata, synchronization and links |
| [crates-io](crates-io) | Partial reads and writes, EOF, flush, shutdown, adapters and copy |
| [crates-net](crates-net) | Generic I/O, TCP acceptance and refusal |
| [crates-workers](crates-workers) | Stealing while a driver is blocked, pinned children, queue draining and 1–16 workers |
| [crates-blocking](crates-blocking) | Worker thread IDs, full-width results and owned jobs on both cores |
| [crates-sockets](crates-sockets) | A and AAAA loopback fixtures, IPv4 and IPv6 TCP and UDP readiness, socket options, half-close and datagrams |
| [crates-echo-test](crates-echo-test) | The real echo workers, an idle client, backpressure and 100 reconnects |
| [crates-echo](crates-echo) | Four-worker loopback example. The first line is its port |

The driver scans the group and dynamic queue once per turn and processes one epoll
event at a time. Each task holds its own wait set and earliest deadline. It lacks
external wakers. The [separate scheduler model](https://github.com/KiwiPopLLC/rokio/blob/fdb6a1481e2b6b3e3051e00c2c030841aca2ec59/model/src/Lib.antt) covers selected wake and polling
rules. It does not establish correctness of the executable.

### Formal checks

With Rattle `3237c1496`, run the contracts step for the bootstrap core,
OS and Rokio in dependency order. Use `--antt Lib.antt=proofs/Lib.antt`
and `--only runtime-workers-rotation` in Rokio's theorem step, then run
typing on that theorem with the dependencies' contracts. Use
`--max-type-depth 12` for the focused checks.

The checked [rotation contracts](src/runtime/workers/rotation.rt) cover
queue bounds, wraparound, local-first selection and the cyclic scan
formula. They assume the documented index and worker-count bounds.
The full library theorem still has open obligations, including raw
pointer accesses. These checks leave descriptor ownership, scheduling
progress and concurrency to separate review and testing.

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE) for upstream attribution.
