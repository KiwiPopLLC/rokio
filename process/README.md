# Asynchronous child processes

The optional [manifest](manifest) exposes `rokio::process` alongside the
regular Rokio modules and macros. It uses Linux x86-64 with glibc 2.36
or later and a kernel with pidfd support. The base runtime and other
manifests retain their standalone builds.

```rattle
use rokio::process::Command;

async fn example() -> Result<usize, isize> {
    let mut cmd = Command::new("printf");
    cmd.args(&["%s", "two words"]);
    match cmd.output().await {
        Ok(out) => if out.status.success() { Ok(out.stdout_len) } else { Err(-5) },
        Err(e) => Err(e),
    }
}

fn main() -> u8 {
    match rokio::block_on(example()) { Ok(Ok(9)) => 0, _ => 1 }
}
```

The glibc spawn adapter clears signal bits registered through Rokio on
the calling thread so children can receive SIGTERM and Ctrl+C normally.
Other mask bits are inherited. A subscribed bit is cleared even if the
caller had already blocked it before registration.

## Building with the self-hosted compiler

Run this in Bash from the Rokio root with `rattle` and a C linker on
PATH. The [tests](tests.rt) also use standard Linux commands including
`sh`, `dd`, `head`, `wc`, `sleep` and `cat`. To build another application,
replace the final row of the manifest with its entry point. Keep
`rokio_base` and the `rokio` facade in dependency order.

```bash
set -e
out=$(mktemp -d)
objects=()
while read -r name root deps; do
    args=(--library-crates core,os --crate-name "$name")
    for dep in $deps; do
        args+=(--interface "$out/$dep.rti" --codegen-interface "$out/$dep.rtc")
    done
    rattle interface "${args[@]}" --output "$out/$name.rti" --codegen-output "$out/$name.rtc" "$root"
    rattle bodies "${args[@]}" --output "$out/$name.b" "$root"
    objects=("$out/$name.b" "${objects[@]}")
done < process/manifest
rattle object --crate-name app -O3 --whole-program --output "$out/app.o" "${objects[@]}"
rattle imports --crate-name app --output "$out/imports.o" "$out/app.o"
cc "$out/imports.o" -o "$out/image"
rattle link --unproved --crate-name app --output "$out/test" --image "$out/image" "$out/app.o"
"$out/test"
```

This build exercises behavior without proving contracts. It uses the
glibc ABI for spawn actions, attributes, signals, process descriptors
and wait status. Use it on the runtime driver thread. Native blocking
callbacks cannot use this adapter.

## Commands and I/O

Call `spawn()`, `status()` or `output()` inside a running runtime.
All three start the process synchronously. The last two return futures
that own their child. A call outside the runtime reports `-6`.
Arguments are passed literally. Invoke a shell explicitly only for
trusted scripts. The child's environment starts with the program's
initial environment. `env`, `envs`, `env_remove`, `env_clear`, `arg0`,
`current_dir` and `process_group` configure later launches. A child PATH
override is searched relative to the child directory. A removed PATH
uses `/bin:/usr/bin`.

* `spawn` inherits standard streams by default. Select `Stdio::null()`,
  `Stdio::inherit()` or `Stdio::piped()` individually. The child receives
  blocking pipe ends. The parent receives nonblocking Rokio endpoints.
* `child.stdin`, `child.stdout` and `child.stderr` are options. Use
  `core::mem::replace(&mut child.stdin, core::Option::None)` to take an
  endpoint. `ChildStdin::shutdown` through `AsyncWriteExt` sends EOF
  immediately. Subsequent writes report `-32`.
* `wait()` closes any stdin still held by the child handle. It leaves
  stdout and stderr available. Drain piped output concurrently or use
  `wait_with_output()` to prevent a full pipe from blocking the child.
  `try_wait()` leaves stdin open. Completed waits retain the exit status
  and `id()` becomes `None`. `ExitStatus` exposes `success`, `code`,
  `signal`, `core_dumped` and `into_raw`.
* `status()` releases piped handles. `output()` sets stdout and stderr
  to piped on the command and drains them concurrently with child exit.
  Read the first `stdout_len` and `stderr_len` bytes of the respective
  arrays. Each holds 16,384 bytes. An overflow drains both streams to
  EOF and waits for exit before returning `-75`. Use the streaming
  endpoints for larger outputs.

## Cancellation and limits

Canceling a borrowed wait leaves the child waitable. `start_kill()`
sends SIGKILL to the direct child using its pidfd. `kill().await` also
waits for it. Killing an already reaped child succeeds. If pidfd creation
fails, waiting falls back to periodic nonblocking checks and signaling
returns `-95`. This avoids signaling a reused numeric PID.

By default, dropping a child or an owning future lets the process
continue. `kill_on_drop(true)` requests termination instead. Drop closes
the pipes and attempts to reap the child on the active driver. Reaping
and signaling on drop are best effort. For guaranteed cleanup, await
`wait` or `kill` before runtime shutdown. Leave SIGCHLD handling and
wait ownership to the process adapter.

Program names, arguments, working directories and complete environment
assignments each fit 1,023 UTF-8 bytes. A command holds 31 arguments
plus argv[0], 16 distinct environment edits, up to 65,536 inherited
environment bytes and 512 final variables. Limit violations report
`-7` on launch. An oversized search candidate reports `-36`. Embedded
NULs, empty environment keys and keys containing `=` report `-22`.
Unlike Rust's Unix command builder, Rokio rejects malformed keys before
launch. Keep descriptors 0 through 2 open. Commands own fixed buffers,
so large groups of commands can require substantial stack space.
