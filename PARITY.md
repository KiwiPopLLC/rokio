# Compatibility with Tokio

[Reference source](https://github.com/tokio-rs/tokio/tree/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/src) · [Upstream tests](https://github.com/tokio-rs/tokio/tree/acee7320aab8c8c1a359dd3eb1b87d17b0e8d03a/tokio/tests) · [Build and test](README.md#build-and-test)

## Async workflows

| Workflow | Rokio checks |
| --- | --- |
| Schedule tasks, local scopes and blocking jobs | [Spawn](tests/spawn/main.rt), [local tasks](tests/spawn/local.rt), [workers](tests/spawn/blocking.rt), [join sets](tests/join-set/main.rt) |
| Coordinate tasks and handle cancellation | [Channels](tests/channels/main.rt), [synchronization](tests/sync/main.rt), [mapped guards](tests/owned/mapped.rt) |
| Run timers, buffered I/O, filesystem and pipe operations | [Time](tests/time/main.rt), [I/O](tests/io/main.rt), [files](tests/fs/main.rt), [pipes](tests/pipe/main.rt) |
| Connect over TCP, UDP and Unix sockets | [Network](tests/net/main.rt), [address resolution](tests/sockets/main.rt) |

Raxum and Rokio Postgres exercise this runtime with live HTTP and database
sessions. Start with a current-thread runtime. Keep asynchronous state on
its driver, including handles passed between tasks.

## Remaining differences

* Async scheduling is single-driver. Native blocking workers do not provide
  a multi-thread work-stealing executor. `spawn_blocking` is unsafe and
  requires isolation from driver state. Cancellation cannot interrupt a
  running blocking callback. Process spawning is unavailable.
* The Linux runtime uses epoll and eventfd. A combined wait has room for
  16 descriptors. A join set holds 16 tasks. File transfers use bounded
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
