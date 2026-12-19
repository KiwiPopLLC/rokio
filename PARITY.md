# Compatibility with Tokio

[Reference source](https://github.com/tokio-rs/tokio/tree/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/src) · [Upstream tests](https://github.com/tokio-rs/tokio/tree/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests) · [Build and test](README.md#build-and-test)

## Unix signals

Compared with [Tokio's multiple listener test](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests/signal_notify_both.rs)
and six other upstream signal tests. Five runs of the [signal fixture](tests/signal/main.rt)
covered 275 deliveries. With `--live`, a parent reads each one-byte
signal number from stdout and sends that signal to the fixture PID.
Checks include Ctrl+C, two listeners, independent tasks, cancellation
and unrelated kinds. The default run needs no external sender.

Rokio uses thread-local subscriptions and Linux signalfd. It lacks
process-wide dispatch across drivers, SIGCHLD and Windows handlers.
`poll_recv` and `recv` wrap the optional event in a Result.
See [mask lifetime and capacity](README.md#unix-signals).

## Async workflows

| Workflow | Rokio checks |
| --- | --- |
| Join futures, cancel on error and race guarded branches | [Polling and cancellation](tests/join/main.rt), [TCP selection](tests/select/main.rt) |
| Schedule tasks, local scopes and blocking jobs | [Spawn](tests/spawn/main.rt), [local tasks](tests/spawn/local.rt), [workers](tests/spawn/blocking.rt), [join sets](tests/join-set/main.rt) |
| Coordinate tasks and handle cancellation | [Channels](tests/channels/main.rt), [synchronization](tests/sync/main.rt), [mapped guards](tests/owned/mapped.rt) |
| Run timers, buffered I/O, filesystem and pipe operations | [Time](tests/time/main.rt), [I/O](tests/io/main.rt), [files](tests/fs/main.rt), [pipes](tests/pipe/main.rt) |
| Connect over TCP, UDP and Unix sockets | [Network](tests/net/main.rt), [address resolution](tests/sockets/main.rt) |

Raxum and Rokio Postgres exercise this runtime with live HTTP and database
sessions. Start with a current-thread runtime. Keep asynchronous state on
its driver, including handles passed between tasks.

Compared 13,122 oneshot traces with Tokio at the linked revision. Each
trace checks emptiness and termination after four actions before and
four after sending or dropping the sender. The actions are close,
try_recv and observation alone. Closing an endpoint does not terminate
the receiver until it observes the result. See [oneshot](tests/channels/oneshot.rt),
[SetOnce](tests/sync/set_once.rt) and [blocking guards](tests/sync/blocking.rt).
Blocking synchronization methods support immediate results only. They
return EDEADLK when waiting would require the same driver to progress.
Cell snapshots require Copy payloads.

Compared 144 poll traces and results across one to 16 branches with
Tokio. Cases include rotating and biased joins, simultaneous errors,
guarded selection, mismatched results and fallback handlers. The
[upstream macro tests](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests/macros_join.rs)
also exercise fairness and output ordering.

## Optional TLS integration

The [OpenSSL stream](openssl/README.md) exercises the TCP readiness
and async I/O contracts used by tokio-openssl. In both TLS 1.2 and
TLS 1.3 loopback tests the client canceled a handshake, read and flush,
sent 2 MiB under backpressure, read a fragmented reply and distinguished
close_notify from a truncated stream. It rejected missing ALPN and sent
the expected SNI. The connector is a separate client-only adapter.

## Child processes

The [optional process tests](process/tests.rt) follow
[Tokio Command and Child](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/src/process/mod.rs)
and upstream process tests for argument zero, changing runtimes, repeated
waits, killing after wait, kill on drop, stdin shutdown and issues
42, 2174, 7051 and 8042. The 16 Rust tests in those ten files passed.
The Rattle tests include 100 concurrent launches, a 512 KiB write under
backpressure, 128 KiB packet-mode output, and a pending writer whose
reader exits. A separate comparison checked child PATH overrides,
environment replacement, signal status, timeouts and capture overflow.
Six Rally fixture processes ran concurrently with matching exit codes.

## Waiting on task sets

Ran 25 [Tokio JoinSet tests](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests/task_join_set.rs)
in the Rust harness. Separate [Rokio tests](tests/join-set/main.rt)
and Tokio cases joined two full 16-task sets concurrently, collected
128 outputs, then ran 12 rounds of canceling 64 tasks by set, checking
each task ID and collecting 64 replacements. Rokio passed with a
32-descriptor process limit. The set now registers one shared eventfd.
The default capacity stays at 16 for existing callers.

## Cooperative scheduling

Ran the two [upstream budget tests](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests/coop_budget.rs)
and compared [Rokio scheduling](tests/join-set/coop.rt) with Tokio on
a current-thread runtime. Both gave a competing task seven polls while
draining 1,000 ready tasks. Checks also covered 128 operations per poll,
restoration on pending, unconstrained work, local tasks, a 259-item
receive batch and semaphore acquisition. The UDP test checks 1,024
loopback datagrams and progress of a competing task. Initial socket
readiness can change the exact number of turns.

[UDP membership and option tests](tests/sockets/main.rt) extend
[Tokio's multicast tests](https://github.com/tokio-rs/tokio/blob/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests/udp.rs#L750).
Compared 260 TTL inputs, loopback flags for both families and IPv4
and IPv6 membership transitions including duplicate joins, absent
memberships and unicast addresses. The comparison mapped Rust
`InvalidInput` without an OS code to `-EINVAL`. Both receivers also
accepted 32 binary datagrams sent to 239.255.31.9 via 127.0.0.1 at TTL
zero. IPv6 payload delivery was not tested.

## Remaining differences

* Automatic operation budgeting covers [selected APIs](README.md#cooperative-scheduling).
  TCP, filesystem and other I/O can yield at different points from Tokio.
  Use explicit budget checks for long-running computation.

* Inline concurrency macros accept up to 16 futures. Selection supports
  simple bindings and common Option and Result patterns. Unbiased
  selection samples the clock. An exhausted selection without a fallback
  reports `-22` through the runtime. See [inline concurrency](README.md#inline-concurrency).
* Ordinary spawn stays on the current driver. The optional
  [parallel API](README.md#parallel-async-jobs) runs independent drivers
  on worker threads. It has no task migration or work stealing. One hundred
  runs checked distinct OS thread IDs, a shared atomic rendezvous, nested
  tasks, timers, cancellation and worker reuse. `spawn_blocking` is unsafe and
  requires isolation from driver state. Cancellation cannot interrupt a
  running blocking callback.
* [Process support](process/README.md) requires an optional glibc build.
  Launch errors use negative errno. Capture holds 16 KiB per stream.
  Use explicit waits for reliable cleanup. Arbitrary descriptor passing,
  non-UTF-8 arguments, uid/gid changes and pre-exec hooks are unavailable.
* The Linux runtime uses epoll and eventfd. A combined wait has room for
  16 descriptors. Join sets use a compile-time capacity. File transfers use bounded
  worker buffers. Check returned errors on allocation and registration.
* Name resolution uses a bounded hosts file and DNS implementation. NSS,
  IDNA and search suffix handling differ from the OS resolver. Lock
  projections take noncapturing functions and sized targets. Owned
  synchronization handles stay on one driver.

## Reproducing the checks

Follow the README for the manifests and any fixtures. The linked Rattle tests
exercise this port. The Rust links identify the reference behavior. The
self-hosted compiler's `--unproved` mode compiles these tests without
verifying source contracts. Run the resulting programs to check behavior.
