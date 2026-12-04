# Native queue reader

`sai-slurm-jobs` projects the installed Slurm client's queue records into the
fields used by the CLI list. It performs one queue query with `SHOW_LOCAL`
under the caller's UID. A single-user selection uses `slurm_load_job_user`.
For an empty queue it also reads the controller's cluster name.

The native filters match the supported `squeue` selectors. The existing Python
projection owns array identity, resource units, elapsed times and presentation.
User names resolve once per distinct UID. Account context continues through the
existing association reader. Exact job allocation uses the installed native
commands independently.

Build against the site's unmodified Slurm 26.05 headers and `libslurm.so.45`.
The executable checks the library API before reading records. A Slurm major
upgrade requires rebuilding and qualifying this reader. Its three state-name
functions are exported Slurm library symbols also used by native commands.
They have the same version boundary as the linked library.

```sh
cc -O2 -Wall -Wextra -Werror -fPIE -pie -I /path/to/include \
  sai-slurm-jobs.c -lslurm -o sai-slurm-jobs
./sai-slurm-jobs --version
```

The shared runtime builder's `--slurm-include-dir` option compiles and includes
the reader in `libexec/<architecture>`, its source and this notice. The CLI uses
its architecture's companion when `squeue --version` identifies the matching
Slurm 26.05 client. Explicit `SLURM_CLUSTERS` selection is handled by `squeue`,
which owns native cluster discovery. Other installations use `squeue --json`. A companion failure
returns an error without retrying a different data source.

SAI source in this directory is Apache-2.0, as specified by the repository
LICENSE. Slurm is GPL-2.0-or-later. The combined executable is distributed under
GPL-3.0-or-later, compatible with both source licenses. COPYING contains GPLv3.
Slurm itself is supplied by the site and retains its own source and notices.
