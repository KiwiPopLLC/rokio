# Rokio

Rokio is an experimental async runtime for [Rattle](https://github.com/anthropics/rattle). The goal is to let Rattle programs handle many connections on a single thread using `async` and `await`.

**Status** — Design stage. There is no runnable release yet.

## First milestone

Run a TCP echo server on x86-64 Linux that can serve a second client while the first sits idle.

- Poll ready tasks on a single thread and wake them when I/O becomes ready.
- Use nonblocking TCP sockets and Linux `epoll`.
- Test that a task which has completed is never polled again.

[rokio-postgres](https://github.com/KiwiPopLLC/rokio-postgres) is the first planned client library. PostgreSQL protocol handling belongs there so the runtime stays independent of the database.
