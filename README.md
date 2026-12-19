# Rokio

Rokio is a current-thread async runtime with native blocking workers for [Rattle](https://github.com/anthropics/rattle).
Its first use case is a loopback TCP server that keeps serving other clients
while one is idle or slow to read.

[Tokio compatibility and remaining differences](PARITY.md)

**Experimental.** Use trusted local inputs on x86-64 Linux. The build uses the self-hosted
Rattle compiler with `--unproved`. This build has no production
safety guarantees.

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

## Cooperative scheduling

Each scheduled poll starts with 128 operations. Inline branches share
the allowance. A spawned task or local task has its own allowance.
When it runs out, the next participating operation wakes its task and
returns pending. For CPU work, put `task::consume_budget().await` in
the loop. Unlike `yield_now`, this normally continues immediately.

```rattle
async fn sum(values: &[u32; 1024]) -> u64 {
    let mut total = 0u64;
    let mut i = 0usize;
    while i < 1024 {
        total += values[i] as u64;
        i += 1;
        rokio::task::consume_budget().await;
    }
    total
}
```

`task::coop::has_budget_remaining()` reports whether more work can proceed.
Use `task::coop::cooperative(future)` to charge an otherwise unbudgeted
future when ready. `task::unconstrained(future)` temporarily disables
the checks during each inner poll and can starve other tasks.

In a custom poll, call `task::coop::poll_proceed(cx)`. Return pending if
it does. Otherwise keep the returned guard in that poll and call
`made_progress()` on success. Dropping the guard without progress
restores the prior budget. Never hold a guard across a suspension.

Task joins, asynchronous UDP sends and receives, semaphore acquisition,
oneshot delivery and closure, and bounded and unbounded MPSC receives
participate. A receive batch costs one operation. Nonblocking
`try_join_next` and `try_recv` remain synchronous. The runtime cannot
preempt a loop that never reaches a budget check or suspension.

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
  `-35`. Each native thread can drive one independent runtime at a
  time. The task queue, active LocalSet, virtual clock and pool pointer
  belong to that thread. Runtime and task IDs use process-wide counters.
  There is no work stealing, panic unwinding or cross-thread task submission.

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

A `task::JoinSet<T>` defaults to 16 tasks. For a larger set, use
`let mut tasks = JoinSet::<u32>::with_capacity::<128>();`.
Its type is `task::JoinSetWithCapacity<u32, 128>`. The bound is fixed
at compile time. A zero-capacity set rejects every spawn. Task types
may differ if they share an output type. `spawn` returns
`Result<AbortHandle, isize>`. A full set rejects a new task with `-28`.
`spawn_on(future, &handle)` targets the active runtime and rejects stale
handles with `-125`. Cloned abort handles work even after detachment.
Each queued or completed task counts toward `len()` until it is collected.

A nonempty set needs only one driver wait slot. The first spawn allocates
an eventfd, retained until the set drops. Each successful spawn replaces
its temporary private signal with the shared wake-up. Detaching a task
disables notification before releasing its handle. The driver scans
completion timestamps on each join, so collecting a large set can take
quadratic time. Use the matching bootstrap core for `empty_slots`.

The same set can mix futures with `unsafe { set.spawn_blocking(work, arg) }`
and `unsafe { set.spawn_blocking_on(work, arg, &handle) }`. Both require
the thread isolation guarantees of `task::spawn_blocking`. A saturated pool
returns `-11` without adding a task. Aborting queued work skips its callback
when a worker takes it. Running work finishes normally, so `shutdown` may
wait for a blocking callback. Each such entry uses a driver task to observe
worker completion. It counts in the live task metric, and its completion
order reflects when the driver observed the result.

`join_next` and `join_next_with_id` deliver completions in driver order.
Canceling either pending wait leaves the collection intact. Use
`try_join_next` or `try_join_next_with_id` for a nonblocking check.
`abort_all` requests cancellation and keeps results available. `shutdown`
also waits and discards the results. `detach_all` relinquishes ownership.
Dropping the set requests cancellation of any tasks still in it.

`join_all().await` consumes the set and returns `Result<Joined<T>, JoinError>`.
The inline collection holds up to the chosen capacity in completion order.
For a custom capacity the return type is `Result<JoinedWithCapacity<T, N>, JoinError>`.
Allow stack space for the handles and the output array when choosing N. Use
`get` and `get_mut` for the remaining range or consume it with `next` and
`next_back`. Tokio panics on a canceled task in this operation. Rokio
returns the first error with its task ID. Failure or cancellation of this
wait drops collected outputs and requests cancellation of outstanding tasks.

## Porting Tokio code

Use the same module and method names as [Tokio](https://docs.rs/tokio/latest/tokio/).
The [TCP test](tests/net/main.rt) uses these paths together.

| Import from Rokio | Operations | Current Rattle behavior |
| --- | --- | --- |
| `runtime::Runtime` | `new`, `spawn`, `block_on`, `run`, `shutdown_timeout`, `shutdown_background` | Scoped groups with a single driver thread |
| `runtime::Builder` | `new_current_thread`, `start_paused`, `max_blocking_threads`, `thread_keep_alive`, `build` | One async driver and a bounded blocking pool |
| `runtime::Handle` | `try_current`, `spawn`, `spawn_blocking`, `metrics` | Submissions require an active matching runtime |
| `task::spawn` | `spawn(future)`, `JoinHandle`, `AbortHandle`, `JoinError` | Runtime-owned tasks on the current thread |
| `task::try_id`, `task::id` | Current spawned task during poll, cancellation and unread output destruction | Outside a spawned task (including the root of `block_on`), returns `None` or `Err(-6)` respectively. The bootstrap has no panic unwinding. |
| `task::yield_now` | `yield_now().await` | Yield for one turn |
| `time::sleep` | `sleep(ms).await` | A `Duration` or a `u32` count of milliseconds |
| `net::TcpListener` | `bind(port).await`, `local_addr()`, `accept().await` | Numeric IPv4 and IPv6. Accept returns the stream alone |
| `net::TcpStream` | `connect(port).await`, `local_addr()` | A `u16` port selects the loopback endpoint |
| `net::TcpSocket` | `new_v4`, `new_v6`, `bind`, `listen`, `connect` | Configure options before connecting or listening |
| `net::UdpSocket` | `bind`, `connect`, `recv_from`, `send_to`, `recv`, `send`, `peek` | Each operation handles one datagram |
| `fs::File`, `fs::OpenOptions` | `open`, `create`, `create_new`, `try_clone`, `set_len`, `sync_all`, `sync_data` | Regular files on local Linux x86-64 filesystems |
| `io::AsyncSeekExt` | `seek`, `rewind`, `stream_position` | Works with files and buffered readers and writers |
| `io::AsyncReadExt` | `read`, `read_exact`, `take`, `chain` | Borrow a fixed array or compose owned readers |
| `io::AsyncWriteExt` | `write`, `write_all`, `flush`, `shutdown` | Use an explicit length for the borrowed array prefix |

Parse bare numeric addresses with `net::IpAddr::from_str(b"::1")` or
`IpAddr::from_slice(&buffer, len)`. Both return network-order octets in
`V4` or `V6` and reject host names, brackets, zone IDs and ports.
`is_loopback()` recognizes 127.0.0.0/8 and ::1. Use `(ip, port)` as a
socket address.

Pass a `u16` for IPv4 loopback or use `SocketAddr::new([127u8, 0, 0, 1], port)`
for a numeric IPv4 address. TCP and UDP methods also accept
`b"127.0.0.1:8080"`, `b"localhost:8080"`, `(b"localhost", 8080u16)`,
`([127u8, 0, 0, 1], 8080u16)` and borrowed addresses. The fallible
`Resolve` trait also accepts existing `ToSocketAddrs` implementations.
`net::lookup_host(address).await` returns a cursor over up to 16 addresses.
Pass a hostname and port as `b"api.example.org:443"` or
`(b"api.example.org", 443u16)`. With a padded buffer, pass
`(&buffer, used, 443u16)` where `used` is a byte count of type `usize`.
The resolver ignores the suffix and rejects zero or out-of-bounds lengths
with `-22`. This form also accepts numeric IPv4 and IPv6 hosts.
A borrowed array of socket addresses,
a cursor with unconsumed results or an IPv6 octet tuple also works.
TCP stream connect, listener bind, UDP bind and UDP connect try addresses
in order until one succeeds. UDP send_to uses the first. Synchronous
operations, including try_send_to, and pre-created TcpSocket handles
require an already resolved address or a literal.

Numeric inputs and case-insensitive localhost (127.0.0.1) bypass I/O.
Other names use /etc/hosts aliases first and then the first numeric
nameserver in /etc/resolv.conf. Each file is limited to 16 KiB. The
resolver sends A then AAAA queries using connected UDP, checks the
question and random transaction ID, and retries truncated replies over
TCP. Each family has a 1500 ms deadline including fallback. A successful
family can supply the result if the other fails. The fixed IPv4-first
order can differ from Tokio's platform resolver. DNS names support ASCII
labels of up to 63 bytes, 253 bytes total excluding a final dot. Replies
are limited to 4096 bytes and eight in-order aliases in the answer section.
No search suffixes, NSS plugins, IDNA conversion or resolver caching.
Errors include -22 for invalid input, -2 for no records, -71 for malformed
answers, -90 for oversized TCP replies and -110 for timeout.

`net::lookup_host_with(address, server)` selects a numeric DNS endpoint
directly for hostname queries. The [loopback tests](tests/sockets/dns.rt)
use an ephemeral resolver and do not contact public DNS. The optional
`--resolver` check requires an isolated fixture with rokio.fixture mapped
to 127.0.0.3 in /etc/hosts and api.test resolving to 127.0.0.1 and ::1.

`SocketAddr::from_str` accepts numeric addresses only.
Use four decimal octets without leading zeros or bracketed IPv6 with
a decimal port in 0 through 65535. Examples include `b"[::1]:8080"`,
`b"[fe80::1%3]:80"` and `b"[::ffff:192.0.2.1]:80"`. Host tuples use
unbracketed IPv6, e.g. `(b"::1", 8080u16)`. Scope IDs are numeric.

`TcpSocket::new_v6()` selects IPv6 explicitly. Bind and connect helpers
choose the address family automatically when creating a socket.
`SocketAddr::new_v6(octets, port, scope)` takes 16 network-order bytes
and a host-order scope ID. Use `ip_v4()` or `ip_v6()` for checked access.
The legacy IPv4 `ip()` returns zeros for IPv6. Flow info is always zero.
Live IPv6 tests skip hosts without IPv6 loopback.

Invalid inputs return -22. All socket
tests use loopback for network traffic.

Pass zero to `TcpListener::bind` to request an available port. The resulting
`local_addr()` gives a `SocketAddr` with `ip()` and `port()`. See the
[echo server](examples/echo/main.rt) for four workers sharing a listener.
The original `bind_loopback` (synchronous), `connect_loopback` and `local_port`
remain available, as do the root `Runtime` and `block_on` shortcuts.

Implement `io::AsyncRead::poll_read` or `io::AsyncWrite::poll_write` to get
the extension methods on other types. Both borrow the stream exclusively.
The [short writer test](tests/smoke/main.rt) demonstrates a writer that
accepts one byte each turn.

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

The three macros await inline on one driver. Each accepts up to 16
futures. Prefix the list with `biased;` to poll in declaration order.

- `rokio::join!(a, b, c)` rotates the starting branch on each poll.
  Completed frames drop in place and their values stay cached. The
  output tuple follows argument order. Zero inputs return `()` and
  one input returns a one-element tuple.
- `rokio::try_join!(a, b, c)` uses the same rotation for futures with
  a common error type. The first observed error cancels pending branches
  and drops cached results. Zero inputs return `Ok(())`.
- `rokio::select!` uses a clock sample to choose a starting branch on
  each poll unless biased. It offers no starvation guarantee. Losing
  futures drop before the selected handler runs. A partial I/O operation
  may already have side effects.

```rattle
use rokio::net::{TcpListener, TcpStream};

async fn choose(first: &TcpListener, second: &TcpListener, allow_first: bool)
    -> core::Option<TcpStream> {
    rokio::select! {
        biased;
        Ok(stream) = first.accept(), if allow_first => core::Option::Some(stream),
        Ok(stream) = second.accept() => core::Option::Some(stream),
        else => core::Option::None,
    }
}
```

Conditions run before any future expression. A disabled
branch is still constructed but never polled. A result that misses its
pattern disables that branch for this invocation. Use an identifier,
`_`, `Some(v)`, `None`, `Ok(v)` or `Err(e)` and separate arms with commas.
General refutable patterns and per-arm configuration attributes are
unsupported. If every branch is disabled, `else` runs. Without `else`
the runtime reports `-22` where Tokio panics.

The two-input functions `future::join(a, b)` and `future::try_join(a, b)`
retain fixed order for existing callers. `future::select(a, b, biased)`
returns `future::Either` and picks its order at construction. A combined
wait supports up to 16 distinct descriptors and the earliest live
deadline. Exceeding that limit returns `-28` from the runtime.
Custom protocol drivers can use `future::merge(&left, &right)` with two
independently polled `core::Wait` values. This Rattle helper combines
read and write interests on the same socket. Failure takes precedence
over an immediate wake, which takes precedence over sleeping.

### Synchronization

Outside a runtime, use `blocking_lock`, `blocking_read`, `blocking_write`,
`blocking_acquire`, `blocking_acquire_many` or their `_owned` variants
for immediately available guards. The channel equivalents include bounded
mpsc `blocking_send`, bounded and unbounded mpsc `blocking_recv_many`,
and mpsc, broadcast and oneshot `blocking_recv`. Oneshot returns an outer
`Result` for runtime errors and an inner one for channel closure. A receive
consumes the oneshot receiver even on failure.

These calls cannot wait for another task on the same driver. A pending
operation or a nested runtime call returns `-35` (EDEADLK). A failed
bounded send returns the original payload. Use async methods when a peer
must run first. See [guards](tests/sync/blocking.rt) and
[channels](tests/channels/main.rt).

`Notify::new()` creates a single-permit event. Use `notified().await` to
wait, `notify_one()` for FIFO, `notify_last()` for LIFO, and
`notify_waiters()` for all existing futures. Repeated unclaimed permits
coalesce. `enable()` registers before polling. Up to 32 waiters can be
registered at once. Canceling a selected waiter transfers its single wake.
`Barrier::new(n)` supports up to 33 participants with 32 parked waits.
Each round elects one leader. Cancellation leaves the arrival counted.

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

Use these types only on the single driver thread. Each lock or semaphore
owns a nonblocking Linux eventfd. Constructors return a signed OS error
on failure. Each queue allows 32 outstanding waiters. A semaphore holds
at most 2,147,483,647 permits, including those currently held. Oversized
acquisitions or a full queue yield `AcquireError::Capacity`. The
[tests](tests/sync/main.rt) exercise closing, cancellation at the queue
head, permit accounting, mutual exclusion across yields and writer order.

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

- `sync::mpsc::channel` uses a fixed ring of copyable values. Clone a sender to
  add a producer. `send` waits for space and `try_send` returns the value
  on failure. `recv` waits for an item and `try_recv` reports `Empty`
  when senders are still live. On `close`, new sends fail and blocked
  senders wake. Buffered messages remain available until drained, then
  reads report `Disconnected`. Dropping the last sender also lets the
  receiver drain. Cancellation while waiting drops a pending send's
  value and leaves an unread message in place for a pending receive.
- `sync::oneshot` transports one owned value, including non-copyable
  values with a destructor. Use `oneshot::Storage::<T>::new()` and
  `oneshot::channel(&mut storage)`. `send(value)` consumes the sender
  synchronously. Await the receiver directly, or use `try_recv`. The
  sender can await `closed()` or call `is_closed()`. Closing the receiver
  preserves a previously sent message. Dropping it releases unread data.

### Unbounded channels

```rattle
use rokio::sync::mpsc::unbounded_channel;

async fn deliver_unbounded() -> bool {
    let (tx, mut rx) = match unbounded_channel::<u32>() {
        Ok(pair) => pair, Err(_) => return false,
    };
    if let Err(_) = tx.send(42) { return false; }
    rx.close();
    match rx.recv().await { Ok(42) => true, _ => false }
}
```

`unbounded_channel::<T>()` returns an owned `UnboundedSender<T>` and
`UnboundedReceiver<T>` in a `Result` with signed OS errors. Messages need
`Drop + 'static` and can be noncopyable. Synchronous `send` never waits
for capacity. A failed send returns the message in `SendError::Closed`,
`Io` (allocation failure, -12) or `Capacity` (length overflow). Use
bounded channels when a fast producer must wait for a slower consumer.

The queue grows in page-rounded blocks of 32 messages. A drained open
queue keeps one block for reuse. Dropping the receiver closes the channel,
drops unread values and frees all blocks. The shared state and two event
descriptors remain until the last handle drops. A `WeakUnboundedSender`
from `downgrade()` can upgrade while a strong sender exists, even after
receiver close. Use `closed().await` to wait for receiver shutdown
(up to 32 concurrent waiters).

`recv`, `try_recv`, `recv_many` and their polling variants follow the
bounded receiver's cancellation and EOF rules. Closing the receiver or
dropping the last sender leaves buffered messages readable. Batch reads
append to a caller array using a mutable length. All handles run on the
same driver. Use `blocking_recv` or `blocking_recv_many` outside a runtime
when data or EOF is already available. Cross-thread sends are unsupported. See the [channel tests](tests/channels/unbounded.rt).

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

`AsyncReadExt` and `AsyncWriteExt` include signed and unsigned 8–128 bit
integers and binary32 and binary64 floats. Use `read_u32().await` for
big-endian values or `write_u32_le(value).await` for little-endian.
A short read at EOF returns `-61`. Cancellation can consume or send a prefix.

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

### Standard streams

```rattle
async fn echo() -> Result<u64, isize> {
    let mut input = rokio::io::stdin();
    let mut output = rokio::io::stdout();
    rokio::io::copy(&mut input, &mut output).await
}
```

`Stdin` implements `AsyncRead`. `Stdout` and `Stderr` implement
`AsyncWrite`. Constructors can run outside the runtime. Each
`as_raw_fd()` returns a borrowed process descriptor (0, 1 or 2).
Dropping the handle leaves that descriptor open. The runtime duplicates
it for each worker transfer of up to 8192 bytes. These are raw Linux
byte streams without Rust's process-wide line buffering. Use one
handle per stream when ordering matters.

A canceled stdin read can still occupy a blocking worker until the next
input or EOF. Retry with the same handle to recover the buffered bytes.
Dropping it may discard those bytes. Default runtime shutdown can wait
for the blocked worker indefinitely. A bounded shutdown can return
while that read remains active. Size the blocking pool for any concurrent
input and output, particularly when waiting for an interactive reply.

Outputs accept bytes before the worker finishes. Await `flush()` to
observe deferred failures such as a closed pipe (`-32`). Like Tokio,
`shutdown()` on these two streams succeeds without flushing or closing
them. Retrying a canceled flush waits for the original write.

### Sockets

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

For IPv4 multicast, pass the group and local interface as four octets
each to `join_multicast_v4` and `leave_multicast_v4`. For IPv6, pass a
borrowed 16-byte group and the interface index to `join_multicast_v6`
and `leave_multicast_v6`. Use the same interface when leaving. The
kernel releases memberships when the socket closes. Invalid addresses
and repeated operations return negative Linux errors.

The `multicast_loop_v4` and `multicast_loop_v6` getters and their
`set_` methods control local delivery of outbound multicast. Set the
IPv4 multicast TTL separately with `set_multicast_ttl_v4` (0 through
255) and read it with `multicast_ttl_v4`. TTL zero keeps traffic on
the host. The [membership tests](tests/sockets/main.rt) use Linux
loopback with IPv6 interface index 1.

## Unix signals

On Linux, await `rokio::signal::ctrl_c()` for one interrupt. For repeated
events, call `rokio::signal::unix::signal(SignalKind::terminate())` and
await `listener.recv()`. Both registration and delivery report signed
OS errors. A notification returns `Ok(Some(()))`. Dropping the receive
future leaves the listener registered. Each listener gets a notification
when a peer reads its signal. Repeated notifications can coalesce.

Register all signal kinds on the driver before starting native workers.
Keep the listeners on that thread. New workers inherit the blocked mask.
Registration of a new kind returns `-16` while this driver's blocking pool
has workers. Foreign or detached threads with unblocked signals can still
receive the default action. Dropping a listener closes its descriptors
but leaves the signal blocked. A later registration may read a signal
that arrived while there were no listeners.

The bootstrap supports HUP, INT, QUIT, USR1, USR2, TERM and WINCH.
Invalid numbers return `-22`, unsupported kinds return `-95` and the
33rd live listener returns `-28`. Each pending receive uses two of the
16 descriptors available to a combined wait.

## Child processes

The [optional process manifest](process/README.md) provides
`rokio::process::Command`, `Child`, standard stream pipes and exit
status on glibc Linux. It supports nonblocking waits and cancellation,
concurrent output capture and explicit termination. The default build
does not link libc. See the [compiled examples](process/tests.rt) for
the 16 KiB capture limit, pipe backpressure and child cleanup.

## Local files

```rattle
use rokio::fs::File;
use rokio::io::{AsyncReadExt, AsyncSeekExt, SeekFrom};

async fn first_two() -> Result<[u8; 2], isize> {
    let mut file = match File::open(b"input.bin").await {
        Ok(f) => f, Err(e) => return Err(e),
    };
    if let Err(e) = file.seek(SeekFrom::Start(0)).await { return Err(e); }
    let mut bytes = [0u8; 2];
    match file.read_exact(&mut bytes).await {
        Ok(_) => Ok(bytes), Err(e) => Err(e),
    }
}
```

Paths are fixed byte arrays of up to 4095 bytes without a trailing NUL.
An embedded NUL returns `-22`. Use `fs::read(path, &mut out)` for a whole
file, or `fs::write(path, bytes, len)` to create or truncate one. A short
read buffer returns `-105` and can contain a partial prefix. Invalid write
lengths fail before opening the file.

`File::options()` returns a mutable `OpenOptions` builder. Configure
`read`, `write`, `append`, `create`, `create_new`, `truncate` and `mode`
before calling `open`. `File::create_new` requests exclusive creation with
read and write access. Cloned handles share a file position and close
independently. As in Tokio, a successful write can mean that a worker
has accepted the bytes. Await `flush()` before using a separate handle
or dropping the file to observe delayed errors. `fs::write` flushes for
you. Use `sync_data` or `sync_all` for durability. A buffered writer
drains before seeking.
A buffered reader accounts for unread bytes on relative seeks and clears
its buffer on success. The low-level `AsyncSeek` trait combines starting
and completing a seek in `poll_seek`.

The module also provides `metadata`, `symlink_metadata`, `try_exists`,
`set_permissions`, `create_dir`, `create_dir_all`, `remove_dir`, `rename`,
`remove_file`, `hard_link`, `symlink` and `read_link`. `fs::copy` uses
`io::copy`, preserves the nine ordinary permission bits and rejects a
destination referring to the same inode with `-22`.

Each file allows one outstanding read or write. `max_buf_size()` defaults
to 8192 bytes. `set_max_buf_size(n)` accepts 1 through 8192 and returns
`-22` otherwise. `try_clone` inherits the limit. Each transfer uses a
pooled worker, an owned buffer and a duplicate descriptor. Small limits
increase scheduling and descriptor overhead. The kernel offset is shared, so
coordinate concurrent use of clones.

Canceling a read retains its data for a retry on that handle. A smaller
retry can leave unread bytes. Seeking, writing and truncating account
for them before changing the file. A canceled write can still finish.
A read after a failed write preserves the error for the next write or
flush. Dropping the handle detaches pending work and loses its result.

Use trusted local paths. Opening files, path-based metadata queries, byte
reads and writes, and `File::sync_data` / `sync_all` run on native workers.
Seeking, truncating, directory enumeration and some metadata operations
still call the kernel on the driver and can delay timers. A canceled open
can still create or truncate a file. Recursive removal is unsupported.
The [filesystem test](tests/fs/main.rt) requires a writable current directory
and creates its own temporary `.rokio-fs-test` directory. It fails if the
directory already exists.

## Parallel async jobs

Use `unsafe { rokio::task::spawn_parallel(future) }` to transfer an owned,
unpolled future to a native worker. Registration returns a Result. Await
the returned handle for the result or a JoinError. The [parallel test](tests/parallel/main.rt)
shows concurrent jobs with nested tasks, timers and cancellation.

Each job occupies one blocking pool thread and runs its own epoll driver.
Use `Builder::max_blocking_threads` to bound parallelism. Local tasks
spawned by a job stay on its driver and are cancelled when it finishes.
Jobs do not migrate. A full queue returns an error. Avoid jobs that wait
for another job in the same pool when all workers can be occupied.

Rattle does not enforce Send here. The future, output and destructors must
be safe to transfer between threads. Keep local handles, borrowed driver
state and non-atomic shared data out of these jobs. Calling `abort()` or
dropping the handle cancels queued work or wakes the worker to cancel at
the next poll. A blocking poll cannot be interrupted. This differs from
the detach behavior of ordinary JoinHandle.

## Blocking work

```rattle
fn square(n: u32) -> u32 { n * n }

async fn compute() -> Result<u32, rokio::task::JoinError> {
    // Only a function of an owned integer runs on this worker.
    let handle = unsafe { rokio::task::spawn_blocking(square, 6) };
    handle.await
}
```

Like [Tokio spawn_blocking](https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html),
a started job runs to completion even after `abort()`. Aborting before
the worker claims the input can cancel the job. Dropping the handle
detaches the work. Await `&mut handle` to keep it after a timeout. A
runtime waits for all its workers by default, including detached jobs.
Workers must be able to finish independently of the async driver.

The bootstrap core lacks thread transfer checks for Rokio's driver-local
types. Calling `spawn_blocking` is **unsafe**. Call from the driver only.
The function, input, output and destructors must be safe on either thread
and must never access the submitting driver's scheduler, channels or
other local state from a worker. A callback can read its own `task::id()`
and drive a separate current-thread runtime with its own blocking pool.
Unlike Tokio, workers do not inherit the submitting runtime's context.
`Handle::try_current()` fails outside an independent driver and
`Instant::now()` uses real time there, even when the parent clock is paused.
Keep every driver-local object on the thread that created it. The function takes one owned argument
instead of a capturing closure. Both input and output must be static.
`BlockingJoinHandle<A, T>` provides `id`, `is_finished` and `abort`.
Async futures continue to run on one driver thread.

### Configuring the pool

```rattle
use rokio::runtime::{Builder, Handle};
use rokio::time::Duration;

async fn check() -> u8 {
    let h = match Handle::try_current() { Ok(h) => h, Err(_) => return 1 };
    if h.metrics().num_workers() == 1 { 0 } else { 2 }
}

fn main() -> u8 {
    let mut builder = Builder::new_current_thread();
    let rt = match builder.enable_all().max_blocking_threads(4)
        .thread_keep_alive(Duration::from_secs(5)).build() {
        Ok(rt) => rt, Err(_) => return 3,
    };
    match rt.block_on(check()) { Ok(code) => code, Err(_) => 4 }
}
```

Blocking workers start on demand and retire after ten idle seconds by
default. Set the thread limit from 1 to 64 (default 64). Invalid limits
return `-22` from `build`. I/O and timers are always enabled.
The pool admits up to 128 jobs including running callbacks. Excess work
or failure to start the first worker yields join error `-11`. An existing
worker can service the FIFO if starting another worker fails. Each job
owns an eventfd and a page-rounded mapping. Aborting queued work skips
its callback when dequeued. The queue mapping is allocated on the
first submission. Mapping failures return `-12`.

### Bounded shutdown

Rokio consumes the runtime in `block_on` and `run`. Select shutdown behavior
**before** driving it, for example
`rt.shutdown_timeout(Duration::from_millis(50)).block_on(root)` or
`rt.shutdown_background().run()`. Tokio takes the shutdown call after
`block_on`. Rokio's default still drains every accepted blocking job.

The timeout bounds the wait for blocking workers after async cancellation.
It uses the real monotonic clock even when async time is paused. Background
shutdown gives the workers zero wait time. Neither option interrupts a
running callback or limits the time spent in synchronous destructors.
As in Tokio, busy workers can continue taking queued jobs, while idle
workers woken by shutdown may cancel queued jobs. Accepted file writes
are mandatory. Await `flush` before shutdown to observe write errors.

A new runtime can start while old workers finish. Each pool retains its
own queue, thread limit and wake words until the last worker exits. A
callback that never returns retains those resources indefinitely.
A surviving blocking handle can be awaited in a new runtime. The
[shutdown tests](tests/spawn/shutdown.rt) use a temporary
`.rokio-shutdown-test` file in the working directory and require that
name to be unused.

`Runtime::handle()` borrows the runtime's identity. Clone it to keep a
handle across `block_on`. `Handle::current` and `try_current` both return
a result because Rokio reports missing context without panicking. A
handle can spawn only while its own driver is active. Before startup
or after shutdown a handle returns canceled joins. Direct
`task::spawn_blocking` outside a runtime returns `-6`. Runtime construction
and handle access are confined to the driver thread.

`metrics()` reports the single async worker and the live dynamically
spawned tasks, excluding the root and statically scoped group. The
blocking thread count, idle count and queue depth are separate snapshots.
These three metrics correspond to Tokio's unstable metrics. Inactive
handles report zero live tasks and blocking counts.

The [worker tests](tests/spawn/blocking.rt) cover queue capacity, FIFO
dispatch on one worker, abort before and after startup, idle retirement,
reuse, stale handles and shutdown. They require the updated bootstrap
core and enough file descriptors for 128 queued and active jobs.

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
  elapsed time. The clock stores nanoseconds. `Duration::from_micros`, `from_millis` and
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

See the [time tests](tests/time/main.rt) for nested deadlines, partial task
cancellation and stream reuse.

### Paused time

Use `Builder::new_current_thread().start_paused(true).build()` or call
`time::pause()` inside a running driver. The clock starts when the
runtime enters `run` or `block_on`. Construct timers inside the async
operation so their deadlines use that clock.

```rattle
use rokio::time::{advance, Duration, Instant, sleep};

async fn test_clock() -> u8 {
    let start = Instant::now();
    if let Err(_) = advance(Duration::from_micros(250)).await { return 1; }
    if start.elapsed().as_micros() != 250 { return 2; }
    sleep(Duration::from_secs(86400)).await;
    if start.elapsed().as_secs() != 86400 { return 3; }
    0
}
```

`advance(duration).await` jumps by the requested amount and yields once.
It does not wait for every expired timer to finish. When idle, the driver
checks ready I/O first and then advances to the earliest deadline. Rokio
uses exact nanosecond deadlines in this mode. Tokio's timer wheel may
round wakeups to milliseconds. A pending external network response can
lose to a virtual timeout. Use local fixtures for deterministic tests.

Queued and running blocking callbacks inhibit automatic advancement.
The driver rechecks outstanding work at most one millisecond after an
idle epoll wait, including for detached jobs. Worker retirement still
uses real time. `resume()` preserves the virtual instant and continues
from there at the normal rate. Runtime exit resets the clock.

Clock controls return `Result<(), isize>`. Use them only on the driver.
An absent runtime returns `-6`, invalid state changes return `-22`,
and advance overflow returns `-75` without changing the clock. See
[the paused time tests](tests/time/paused.rt).

## Build and test

Use the [self-hosted Rattle compiler at 3237c1496](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source).
Bootstrap it once in a separate checkout and put its `rattle/build` directory
on `PATH`. The stock compiler recognizes the Linux calls in
[bootstrap/os/lib.rt](bootstrap/os/lib.rt).

From the repository root, run the following in Bash. Each manifest lists
the crate name, source root and dependencies in build order. The command
converts those rows to Rattle's `name=root,dependency,...` arguments.
Only the local `core` and `os` crates may declare language items, intrinsics
and system calls.

```bash
manifest=crates
mapfile -t inputs < <(sed 's/ /=/; s/ /,/g' "$manifest")
rattle build --unproved --crate-name app --output ./test-app \
    --library-crates core,os "${inputs[@]}" && ./test-app
```

The smoke test prints `DFD` and exits with status zero. For repeated builds
add `--watch` after `build` and run `./test-app` in another terminal after
each successful build. The compiler keeps the build state in memory.
This workflow skips proofs. Use trusted local fixtures only.

The bootstrap core also exposes the loader's immutable NUL-separated
argument and environment bytes as `core::process::arguments()` and
`core::process::variables()`. These are the initial process strings.
The accessors use the `inputs` intrinsic. `len()` counts all bytes
including terminators and `byte(index)` returns zero outside the region.
Reading those strings requires no system calls.

For compatibility with Rally, `core::process::terminal_size(fd)` returns
the Linux terminal dimensions as (columns, rows) or a negative errno.
`core::process::stdout_write(data, start, len)` performs one checked
synchronous write and returns its byte count or a negative errno. Use
Rokio's async stdout when blocking the driver would stall other tasks.

### Test programs

Set `manifest` to the desired filename and repeat the commands above.

| Manifest | Program |
| --- | --- |
| [crates](crates) | Scheduler, cancellation, partial writes and drop order. Expect `DFD` |
| [crates-join-set](crates-join-set) | Completion order and IDs, capacity, timeout, detach and shutdown |
| [crates-inputs](crates-inputs) | Loader block bounds. Also run with `ROKIO_CHECK=one=two` and arguments `"two words" "" end` |
| [crates-parallel](crates-parallel) | Simultaneous worker drivers, cancellation and reuse |
| [crates-spawn](crates-spawn) | Nested spawning, detachment, result ownership, abort and shutdown |
| [crates-time](crates-time) | Intervals, nested deadlines and shared acceptors |
| [crates-owned](crates-owned) | Spawned producers and consumers, shutdown and owned channel cleanup |
| [crates-channels](crates-channels) | Bounded queues, one-shot ownership, watch updates, broadcast lag and closure |
| [crates-sync](crates-sync) | Semaphore queues and scoped lock guards |
| [crates-join](crates-join) | Inline joins, error propagation, polling order and owned result cleanup |
| [crates-select](crates-select) | Simultaneous socket waits, deadlines and reuse of canceled acceptors |
| [crates-fs](crates-fs) | Regular file I/O, open flags, cloning, buffered seeks, metadata, directory creation, links and copy |
| [crates-stdio](crates-stdio) | Standard descriptors and empty I/O. Pass `c` to copy stdin, `l` for UTF-8 lines up to 64 bytes, or `t` to test delayed input. See [pipe fixtures](tests/stdio/main.rt) |
| [crates-io](crates-io) | Partial reads and writes, EOF, flush, shutdown, adapters and copy |
| [crates-net](crates-net) | Generic I/O, TCP acceptance and refusal |
| [crates-signal](crates-signal) | Signal registration, capacity, worker masks and opt-in live delivery |
| [crates-sockets](crates-sockets) | TCP, UDP and Unix-domain sockets, readiness, socket options and half-close |
| [crates-pipe](crates-pipe) | Linux anonymous pipes, readiness, backpressure, descriptor ownership and optional FIFO tests |
| [crates-echo-test](crates-echo-test) | The real echo workers, an idle client, backpressure and 100 reconnects |
| [crates-echo](crates-echo) | Four-worker loopback example. The first line is its port |

The driver scans the group and dynamic queue once per turn and processes one epoll
event at a time. Each task holds its own wait set and earliest deadline. It lacks work stealing
and external wakers. The [separate scheduler model](https://github.com/KiwiPopLLC/rokio/blob/fdb6a1481e2b6b3e3051e00c2c030841aca2ec59/model/src/Lib.antt) covers selected wake and polling
rules. It does not establish correctness of the executable.

`TcpStream::split` borrows the socket and `into_split` consumes it. Both return a `Result` because the writer needs one extra close-on-exec descriptor for independent epoll waits. Dropping a borrowed writer leaves the socket open. Dropping an owned writer shuts down writes unless you call `forget`.

`io::BufReader::<_, 4096>::new(reader)` and `io::BufWriter::<_, 4096>::new(writer)` store their capacity inline. Zero capacity bypasses buffering. `buffer()` returns the array, start offset and live length. Pending flushes preserve the unsent suffix. Flush or shut down before taking the writer back. Dropping a wrapper or calling `into_inner` discards remaining buffered bytes.

`mpsc::Sender` provides `reserve`, `try_reserve`, `reserve_many` and `try_reserve_many`. A borrowed permit may send after receiver close. Unused permits and unclaimed iterator slots release capacity on drop. Closing a receiver waits for queued messages and reservations to drain before reporting disconnection. Canceling a pending reservation loses its place in the semaphore queue.

### Delimited input

Import `io::AsyncBufRead` and `io::AsyncBufReadExt` for `BufReader`.
`fill_buf().await` returns the available length. Inspect `buffer()` and
call `consume(n)` to advance. Buffered operations require nonzero capacity.
`read_until(delimiter, &mut bytes, &mut len).await` appends through the
delimiter and returns the count added by this call. EOF returns zero when
nothing was read. Cancellation preserves the updated length. On `-28`,
the destination is full and the next byte remains buffered. An initial
length outside the array returns `-22`.

### Owned permits, timeouts and batch receives

Use `tx.clone().reserve_owned().await` or `tx.clone().try_reserve_owned()`
to reserve a slot and move the sender into an `OwnedPermit`. Only permits
from `owned_channel` can outlive local channel storage. Both `send(value)`
and `release()` return the sender. Dropping the permit releases the slot.
Use `same_channel`, `same_channel_as_sender` and `sender_strong_count`
to inspect channel identity and handle lifetime.

`tx.send_timeout(value, duration).await` returns the original value if
the channel closes, the reservation times out or the driver fails.
`rx.recv_many(&mut out, &mut used, limit).await` appends to the caller's
array and returns the number added. It waits for the first item only.
A zero limit or a drained closed channel returns zero. A positive limit
is capped at remaining array space. A full array returns `-28` before
reading and an invalid starting length returns `-22`. Cancellation while
waiting leaves both the queue and the caller's buffer unchanged.

`mpsc::Sender::closed().await` returns `Result<(), isize>` and wakes all
registered listeners on receiver close or drop. Canceling a listener has
no effect on send capacity. Each bounded channel uses three event descriptors
for items, spaces and shutdown.

`Sender::downgrade()` returns a cloneable `WeakSender`. It retains storage
but does not keep the receive stream open. `upgrade()` returns a
`core::Option<Sender>` while at least one strong handle remains, including
a sender held by an owned permit. An upgraded sender still observes any
receiver closure. Both handle types expose `strong_count` and `weak_count`.
Receivers expose `sender_strong_count` and `sender_weak_count`.

### Shared initialization

Use `sync::SetOnce::<T>::new()` when one task supplies the value and
other tasks call `wait().await`. Canceling a wait leaves other waiters
registered. The first successful `set(value)` wakes them all. A later
attempt returns `SetOnceError(value)`. Both cell types support independent
snapshots via `clone()` for Copy payloads. See [publication tests](tests/sync/set_once.rt).

Use `sync::OnceCell::<T>::new()` and `cell.get_or_init(load).await`
where `load` is a zero-argument async function returning T. Only one
initializer runs at a time. Concurrent callers receive references to
the same value. With `get_or_try_init`, an error goes to the caller
running the initializer. Waiters can retry after an error or cancellation.
Avoid recursively initializing the same cell, which waits on itself.

`set` returns the rejected value in `SetError::InitializingError` while
an initializer runs or `SetError::AlreadyInitializedError` after success.
`get_mut` and `take` require exclusive access. The cell is restricted to
one driver and accepts function pointers. Capturing closures are
unsupported. Contention uses one lazily allocated event descriptor,
with cooperative polling if allocation fails. See
[compiled examples](tests/sync/once_cell.rt).

### In-memory byte streams

`io::duplex(capacity)` returns two connected `DuplexStream` endpoints.
`io::simplex(capacity)` returns a `SimplexReader` and `SimplexWriter`.
Both constructors return Result. Each direction holds up to the requested
capacity in an 8,192-byte ring with two event descriptors. Larger requests
return -22. At zero capacity a nonempty write waits until closure.

A full buffer applies backpressure. Shutdown closes only the outgoing
direction. Readers drain queued bytes before EOF. Dropping a reader wakes
a blocked writer with -32, including for subsequent empty writes.
Canceling a pending read or write leaves queued data unchanged. Canceling
`write_all` can leave a prefix delivered. The endpoints run on one driver
and yield after 64 nonempty poll attempts. See [stream tests](tests/io/memory.rt).

`io::copy_bidirectional(&mut a, &mut b).await` returns the byte counts
`(a_to_b, b_to_a)`. Each direction flushes and shuts down its destination
at EOF while the reverse path can continue. The first I/O error ends
the relay. Cancellation or failure can discard bytes already read.
`copy_bidirectional_with_sizes` accepts two additional limits from 1
through 8,192 and returns -22 for invalid limits. Both variants reserve
two 8,192-byte buffers in the future. The [relay cases](tests/io/memory.rt)
exercise loopback TCP, short writes, half-close and disconnected peers.

### Unix-domain sockets on Linux

`net::UnixListener::bind(b"service.sock")` is synchronous.
`listener.accept().await` returns a stream and peer address.
`UnixStream::connect(path).await` and `UnixStream::pair()` yield
nonblocking streams implementing `AsyncRead` and `AsyncWrite`.
Use the extension traits for `read`, `write_all` and `shutdown`. A write
shutdown leaves the receive side usable. A full connection backlog can
return `-11` from connect. Retrying requires a new connection attempt.

`net::UnixDatagram` supports `pair`, `unbound`, `bind`, `connect`,
`send`, `recv`, `send_to`, `recv_from` and their `try_*` I/O forms.
Send calls take a buffer and a byte count. Zero-length datagrams are
messages. Receiving into a short buffer discards the rest of the message.

Pathnames are nonempty byte arrays without NUL, up to 107 bytes. The
caller owns cleanup of the filesystem entry. Use
`net::unix::SocketAddr::from_pathname_prefix(&buf, len)` to select a
nonempty prefix of a larger buffer. For a Linux abstract name,
use `net::unix::SocketAddr::from_abstract_name` with up to 107 bytes,
including any embedded NUL. Pass the address by reference to
`UnixListener::bind_addr`, `UnixStream::connect_addr` or a datagram
destination. Inspect addresses with `is_unnamed`, `as_pathname` and
`as_abstract_name`. The last two copy into caller storage and return
a length, `-22` for a different address kind or `-28` for a short buffer.

Dropping a pending accept or read cancels the wait. Each socket owns its
descriptor and allows one borrowed async operation at a time. Peer
credentials, ancillary data and Unix-specific split halves remain open.
The [socket tests](tests/sockets/unix.rt) need a writable working directory
with `rokio-test-uds.sock` unused.

### Buffered text and binary records

Import `rokio::io::AsyncBufReadExt` and call `reader.lines::<256>()`
or `reader.split::<256>(delimiter)`. The capacity is the maximum payload
in bytes. `next_line().await` strips LF or CRLF and checks UTF-8.
`next_segment().await` removes just the delimiter and accepts binary data.
Both return `Result<core::Option<Segment<N>>, isize>`. Only the first
`len` bytes of `segment.bytes` belong to the record. A final unterminated
record is returned before EOF. A trailing delimiter adds no extra record.

Dropping a pending next operation or encountering a reader error leaves
partial data on the adapter. An oversized record is consumed through its
delimiter or EOF and returns -28. Invalid UTF-8 returns -84. The next
call starts a new record in both cases. `into_inner()` discards any partial
record. See [the compiled reader tests](tests/io/lines.rt).

`read_line(&mut bytes, &mut len).await` appends UTF-8 including the line
ending and returns the number of bytes added. Invalid UTF-8 leaves the
logical length unchanged. Canceling this operation can consume bytes
without advancing the length. Use `lines` for cancellation-safe framing.

### Composing buffered streams

`BufStream::<_, 4096, 1024>::new(socket)` buffers reads and writes
independently. The two capacities are compile-time byte counts.
Reading does not flush pending output. Flush before awaiting a reply or
calling `into_inner`, which discards both buffers. A `BufReader` forwards
writes and a `BufWriter` forwards reads when the inner type supports them.

`take` and `chain` preserve `AsyncBufRead` for buffered inputs. At its limit,
`take` returns EOF without polling the source. Reset the limit to expose
the remaining bytes. `empty()` also accepts writes and seeks to zero.

`io::copy_buf(&mut reader, &mut writer).await` consumes only accepted
bytes. It retries interrupted reads and writes, flushes at EOF and when
input stalls, and returns -32 on a zero write. Cancellation leaves unsent
input in the reader. The array-based writer requires a temporary copy of
at most 256 bytes per poll. See [the adapter tests](tests/io/adapters.rt).

### TLS client streams

The [optional OpenSSL client](openssl/README.md) adds verified TLS,
ALPN and channel binding over a nonblocking TCP stream. It is used by
Rokio Postgres. `TcpStream::as_raw_fd()` borrows the socket descriptor
for native adapters. The stream retains ownership. Keep it alive and
leave the descriptor open and nonblocking.

### TCP socket controls

`TcpSocket::set_reuseport` enables Linux port sharing before binding.
Both TcpSocket and TcpStream expose `linger`, `set_linger` and
`set_zero_linger`. Linux truncates the duration to whole seconds.
A positive linger can block the driver on close. An enabled zero
duration requests an abortive close. Pass `core::Option::None` to disable it.

`TcpStream::set_quickack` requests immediate acknowledgments. The kernel
can change this setting again. The stream also exposes Linux keepalive,
keepidle and keepintvl (seconds), keepcnt (probes) and user_timeout
(milliseconds), each with a matching setter. These extra controls support
database connections without exposing raw descriptors. The
[socket tests](tests/sockets/main.rt) exercise inheritance and invalid values.

### Owned semaphore permits

Use `OwnedSemaphore::new(n)` or `Semaphore::into_owned()` to move
permits into spawned tasks on one driver. These fallible constructors
allocate shared storage. The handle serves the role of Tokio's
`Arc<Semaphore>` and dereferences to the same FIFO semaphore.

`sem.clone().acquire_owned().await` and `acquire_many_owned(n)` consume
a handle. The corresponding try_ methods return immediately. Canceling
an acquisition removes its place in the queue. Dropping a permit returns
its share unless `forget` consumed it. Splitting too many returns
`TryAcquireError::NoPermits`. Merging a permit from another semaphore
returns that permit unchanged. See [the owned-task tests](tests/owned/main.rt).

### Moving lock guards into spawned tasks

`OwnedMutex::new(value)`, `OwnedRwLock::new(value)`, and
`OwnedRwLock::with_max_readers(value, n)` provide cloneable, single-driver
handles. Existing locks can be converted with `into_owned()`. Construction
returns a Linux error on allocation failure. Like Tokio's Arc receivers,
`lock_owned`, `read_owned`, `write_owned` and their `try_` counterparts
consume one handle. Clone it first if the caller needs to keep using it.
Guards keep the allocation alive. Borrowed and owned acquisitions share
the same queue and cancellation rules. A write guard's `downgrade()` holds
one reader permit throughout the transition. These handles cannot be
shared across OS threads. See [the cancellation tests](tests/owned/main.rt).

### Mapping lock guards

Use `map` to narrow a guard to one part of the protected value. The
result holds the original permits until dropped, including across an
await or task cancellation. Mapping again narrows the same guard.

```rust
use rokio::sync::{MutexGuard, MappedMutexGuard};

fn second(pair: &mut [u32; 2]) -> &mut u32 { &mut pair[1] }

fn project<'a>(g: MutexGuard<'a, [u32; 2]>) -> MappedMutexGuard<'a, u32> {
    MutexGuard::map(g, second)
}
```

Borrowed and owned mutex and write guards take a noncapturing
`fn(&mut T) -> &mut U`. Read guards take `fn(&T) -> &U`. Use
`try_map` with a callback returning `core::Option` of the reference.
`None` yields `Err(original_guard)` with the lock still held, including
any mutations the callback made. The target must be sized. An owned
target must also be static. Owned guards keep the lock allocation alive
even after every external handle is dropped.

Borrowed and owned write guards support `downgrade`, `downgrade_map`
and `try_downgrade_map`. The mapping callback borrows the value immutably
while the lock is still exclusive. Success keeps one reader permit and
releases the rest. Failure keeps the exclusive guard. Mapped write guards
cannot be downgraded. Rokio retains its borrowed `RwLockWriteGuard` alias
for `MutexGuard`, so the same downgrade operations also work on a borrowed
mutex and keep its only permit. See [the mapping tests](tests/owned/mapped.rt)
for queued writers, nested projections and cancellation.

`sync::OwnedNotify::new()` and `Notify::into_owned()` allocate a shared
notification handle for tasks on the same driver. Move a clone into
`notified_owned()` to create a `sync::futures::OwnedNotified` without a
borrow. Borrowed and owned waiters share the 32 registration slots and
one stored permit. Dropping a selected waiter reassigns a single wake.
Broadcasts cover futures already created, even before their first poll.

### Directory entries

`fs::read_dir(path).await` opens a Linux directory. Call
`next_entry().await` until `Ok(None)`. The iterator skips dot and dot-dot
and preserves filesystem order. It yields before each 4096-byte refill.
Dropping a pending read leaves the next visible entry available.
Each `DirEntry` shares the open descriptor and can still call
`metadata().await` after the iterator is dropped. Both metadata and
`file_type().await` describe the link itself for symlinks. Use
`file_name()` for raw bytes and length (up to 255 bytes), `ino()` for
the inode, or `path(&mut out)` for a joined path. A short path buffer
returns -36 without changing it. Filesystem calls run on the driver.

Custom futures can use `Receiver::poll_recv(cx)` and
`poll_recv_many(cx, &mut buffer, &mut used, limit)` on bounded mpsc
channels. Pending calls register the read descriptor and leave the queue
and output untouched. Only one task may use the receiver at a time. The
next poll or `try_recv` consumes any pending wake. Batch reads wait only
for the first item. At EOF a single receive returns
`Err(RecvError::Disconnected)` and a batch returns `Ok(0)`. Both paths
wait for outstanding permits and queued messages after receiver close.

### Whole-stream reads

`AsyncReadExt::read_to_end(&mut bytes, &mut len)` appends until EOF and
returns the number added. Progress survives cancellation and I/O errors.
`read_to_string` takes the same arguments and commits the new length only
on success. It checks UTF-8, including a multibyte character split across
reads. `fs::read_to_string(path, &mut bytes)` starts at zero. Only the
reported prefix is valid. Unused buffer space can change even on failure.

These operations retry interrupted reads, reject invalid lengths with
`-22` and report invalid text as `-84`. When the buffer fills, a one-byte
probe distinguishes EOF from overflow (`-105`, consuming that extra byte).
Use `take` to stop at a known size without probing the underlying stream.
The [I/O tests](tests/io/main.rt) follow Tokio's
[byte](https://github.com/tokio-rs/tokio/blob/acee732/tokio/tests/io_read_to_end.rs)
and [text](https://github.com/tokio-rs/tokio/blob/acee732/tokio/tests/io_read_to_string.rs)
cases with fixed storage and signed Linux errors.

### Task-local values

Use [`task_local!`](https://docs.rs/tokio/latest/tokio/macro.task_local.html)
at module scope. A key holds a separate value for every scoped future.

```rust
rokio::task_local! {
    static REQUEST_ID: u32;
}

async fn read_id() -> Result<u32, rokio::task::AccessError> {
    rokio::task::yield_now().await;
    REQUEST_ID.try_get()
}

async fn example() -> bool {
    match REQUEST_ID.scope(42, read_id()).await {
        Ok(42) => true, _ => false,
    }
}
```

`task::LocalKey<T>::scope` owns its value in a
`task::futures::TaskLocalFuture<T, F>`. The wrapper installs a borrowed
view during each poll and while dropping the inner future, including
on abort. It restores the previous binding before returning control.
Spawning a separate task or blocking callback does not copy the binding.
Nested scopes temporarily shadow it. Pinned `take_value()` returns an
`Option<T>` and leaves the key unavailable inside that wrapper, even if
there is an outer binding. The key uses one pointer slot per native thread.

`sync_scope` takes a function pointer. `with` and `try_with` pass a
shared reference to a function pointer, and `get` and `try_get` copy a
`Copy` value. All four accessors return `Result<R, AccessError>` because
the bootstrap does not unwind panics. The borrowed callback cannot return
a reference to the value. Rokio permits synchronous nested installation
during a shared lookup. Tokio can panic for this reentrant use.
See the [task-local tests](tests/spawn/scoped.rt).

### Local task sets

`task::LocalSet` owns a separate queue on the current thread. You can
spawn into the set before starting the runtime. An immediately ready
root returns before local tasks run. Unfinished tasks stay in the set
when the root completes or `run_until` is canceled.

```rattle
async fn value() -> u32 { rokio::task::yield_now().await; 42 }

fn main() -> u8 {
    let set = match rokio::task::LocalSet::new() { Ok(s) => s, Err(_) => return 1 };
    let handle = set.spawn_local(value());
    match rokio::block_on(set.run_until(handle)) {
        Ok(Ok(42)) => 0, _ => 2,
    }
}
```

Await the set itself to drain its queue, including detached descendants.
Dropping it cancels pending tasks in place and wakes surviving join
handles. During polls of the root and local children, `task::spawn_local`
and `JoinSet::spawn_local` select the innermost set. Elsewhere they
report -6. Use `JoinSet::spawn_local_on(future, &set)` or
`set.spawn_local(future)` for explicit placement. Ordinary `spawn`
continues to use the runtime queue. Set IDs share the runtime ID space.
Runtime task counts exclude local tasks.

Compared with [Tokio's LocalSet](https://docs.rs/tokio/latest/tokio/task/struct.LocalSet.html),
construction is fallible because the set owns a wake descriptor.
`set.block_on(runtime, future)` consumes the runtime. Drive one root
per set at a time. Recursive polling of the same set reports -35.
Each turn polls a snapshot of the queue once. The combined wait
budget of 16 distinct descriptors includes the set's wake descriptor,
root and all children. Overflow reports -28. Timers share one earliest
deadline. There is no persistent enter guard, panic policy or migration
between threads. As elsewhere in Rokio, native blocking callbacks must
never access the single-threaded scheduler.

### Unix pipes and readiness

`net::unix::pipe::pipe()` returns a nonblocking `(Sender, Receiver)`.
Use `AsyncWriteExt` and `AsyncReadExt` for backpressure and exact reads,
or `try_write(&data, len)` and `try_read(&mut buf)` for one attempt.
A pending poll transfers no bytes. A cancelled multi-step operation
may have transferred a prefix. As in Tokio, sender shutdown flushes.
Dropping the last writer signals EOF once buffered bytes are drained.
A closed reader causes a write to fail with `-32`.

`pipe::OpenOptions::new().open_receiver(path)` and `open_sender(path)`
open an existing FIFO synchronously with O_NONBLOCK and O_CLOEXEC.
Paths accept at most 4095 non-NUL bytes. The default checks the
descriptor type and rejects non-FIFOs with `-22`. Use `unchecked(true)`
only on a known pipe. A writer without a reader receives `-6`. A reader
waits for the first writer, then sees EOF when writers disconnect.
Linux `read_write(true)` keeps both ends open and suppresses that EOF.
The caller owns creation and removal of the filesystem entry.

`into_blocking_fd()` and `into_nonblocking_fd()` transfer ownership.
`Sender::from_owned_fd` and `Receiver::from_owned_fd` check the type
and access direction and enable nonblocking mode. Changing mode affects
duplicates of the same open file description. The unsafe raw constructor
requires exclusive ownership. Closing the descriptor manually while it
is owned by Rokio violates that requirement.

Pipes and TCP, UDP and Unix sockets support `ready(Interest::READABLE)`
and `ready(Interest::WRITABLE)`. Combine interests with `add` on sockets.
Socket waits borrow the socket exclusively. Pipes wait on one direction.
Readiness is a fresh poll snapshot, so retry after `-11`. The `try_io`
callback is a function pointer taking the borrowed descriptor number.
It must leave the descriptor open and nonblocking. Stream and pipe
`try_read_vectored` and `try_write_vectored` accept arrays of
`io::IoSliceMut` and `io::IoSlice` built from borrowed arrays. One
system call processes at most the first 1024 entries.

For [the FIFO cases](tests/pipe/main.rt), build `crates-pipe`, then
run the binary with `--fifo` in a temporary directory containing a
FIFO named `test.fifo`. Without arguments the tests use anonymous pipes.
The pinned compiler's Linux syscall table lacks fork, execve and wait4.
Child-process spawning and Tokio's process-to-pipe conversions remain
unsupported. Regular `fs::File` handles are separate from pipe descriptors.

### Bootstrap thread-local records

`#[thread_local] static SLOT: core::ThreadLocal<T>;` reserves a separate
slot on each native thread. The unsafe `SLOT.get_or_init(initial)`
returns a pointer valid only on that thread, until it exits. The first
access initializes the slot. Later jobs on a reused worker see the same
record. A replacement worker receives a fresh slot. Use only copyable
records with no cleanup obligations. The bootstrap helper has no exit
destructor. Never pass the pointer through a job result.

This facility also supports Rastro's scoped subscribers. The async
driver, its task queue and the blocking pool retain their existing
ownership rules. See [worker lifecycle tests](tests/spawn/blocking.rt).
