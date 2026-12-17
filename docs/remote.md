# Remote HEC-RAS execution

Select a version 1 JSON profile under **More options** and use **Working Copy**
mode to dispatch plans to Docker, Slurm, or Windows PsExec workers you are
authorized to use. Each plan's staged project tree is copied into a private job
bundle and sent to, or mounted by, the chosen worker. The runner retrieves the
final plan HDF into the local worker slot, where standard local HDF QA and
atomic publication still apply.

For Docker and Slurm, **Force geometry preprocessing** enables the native
geometry step in the private plan and removes the disposable `.c##` tables.
It keeps the geometry HDF so the worker can use its authored layer associations.

The portable Windows build bundles the required `ras-commander` remote adapters,
so you do not need to install Python on the controller (source installs include
`ras-commander[compute]>=0.127.0` automatically, and no extra `remote-docker`
package is needed because the Docker backend uses the Docker CLI). Use a
compatible HEC-RAS version on the controller and worker and complete any
required HEC-RAS terms acceptance on the worker before running. Profiles accept
only the fields shown below and the documented optional fields. Authentication
comes from the current user and their environment or client configuration.

## Docker

Use a configured Docker CLI/daemon with Linux containers, for example Docker
Desktop. The daemon must be able to bind-mount the controller's scratch
directory and return writes through the same paths. The adapter doesn't upload
bind mounts to a separate Docker host. Use a trusted, preinstalled portable
image with a compatible `ras_commander.remote.execute_request`, Python, and
HEC-RAS runtime (including Wine when applicable), and specify its immutable
repository digest. A native `DockerWorker` HEC-RAS image or arbitrary tagged
image does not implement this protocol. Set **Cores per plan** to `1`.

```json
{
  "version": 1,
  "backend": "docker",
  "image": "registry.example.org/hydraulics/hecras@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "ras_executable": "C:\\Program Files\\HEC\\HEC-RAS\\6.6\\Ras.exe",
  "memory": "4g"
}
```

`memory` is optional. The Docker context, local registry authentication, and
scratch drive sharing are configured outside the profile. The adapter expects
the image already to be available and does not pull it.

Both portable examples use Wine. The Windows path inside the prefix selects the
Wine launcher. Configure `RAS_COMMANDER_WINE_PREFIX_SEED` and
`RAS_COMMANDER_WINE_PYTHON` in the trusted image. Use a POSIX `ras_executable`
only if the image can execute that path directly. Use the exact project stem
and lowercase plan, geometry and flow extensions (`Model.prj`, `Model.p01`,
`Model.g01`, `Model.u01`) on case-sensitive filesystems.

## Slurm

Set up an SSH login with host verification and noninteractive authentication
in the current user's OpenSSH configuration. Use `ssh` and `scp` from the same
OpenSSH 9+ installation on PATH. Result retrieval requires SFTP support on the
server. The cluster needs Slurm (including accounting visible through
`sacct`), Apptainer, Python 3 for the Slurm launcher, and a trusted portable
SIF containing the compatible ras-commander and HEC-RAS runtime. Use a private,
writable, cluster-visible scratch directory. A single-task Slurm array job is
submitted for each plan; set **Cores per plan** to `1`.

```json
{
  "version": 1,
  "backend": "slurm",
  "hostname": "slurm.example.org",
  "username": "hydraulics",
  "remote_scratch": "/scratch/hydraulics/ras-runner",
  "apptainer_image": "/apps/hecras/hecras-6.6.sif",
  "apptainer_image_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "ras_executable": "C:\\Program Files\\HEC\\HEC-RAS\\6.6\\Ras.exe",
  "partition": "compute",
  "time_limit": "02:00:00",
  "memory": "4G"
}
```

Optional keys are `partition`, `account`, `qos`, `time_limit` (default
`02:00:00`), `memory`, and SSH `port` (default `22`). Select an SSH host for the
specific cluster you want to use. Slurm job directories and their logs remain
under `remote_scratch` for the site's normal retention or cleanup.

## Windows PsExec

Install **Sysinternals PsExec.exe** on the Windows controller and put it on
PATH. Set up the Windows worker beforehand for PsExec using the current
Windows identity. It needs a named SMB staging share writable by that user,
an authorized interactive session, and HEC-RAS installed and ready to compute.
The worker folder must be the same directory from the worker's perspective as
the UNC share is from the controller's. Include a versioned folder such as
`6.6` in `ras_executable` so the worker can identify the HDF result format.

```json
{
  "version": 1,
  "backend": "psexec",
  "hostname": "ras-worker.example.org",
  "share_path": "\\\\ras-worker.example.org\\RasRemote",
  "worker_folder": "C:\\RasRemote",
  "ras_executable": "C:\\Program Files\\HEC\\HEC-RAS\\6.6\\Ras.exe",
  "session_id": 2
}
```

The plan uses the batch's requested core count. File and folder names used by
PsExec must meet the profile's conservative Windows path syntax. If local
cancellation or timeout interrupts PsExec, ras-commander does not expose an API
to stop the remote solver. The worker's solver and private SMB job directory
may remain until the remote job exits or the operator handles them.

## Timeouts, cancellation, and output

- The batch's runtime limit includes private staging, queue time, computation,
  and retrieval. If unset, remote jobs use a one-hour controller deadline.
  Slurm's scheduling time limit is separate.
- On interruption the controller stops the isolated local worker. It attempts
  to remove the owned Docker container or cancel the known Slurm job. Cleanup
  is bounded and best effort. An interruption during submission can leave an
  accepted job whose ID never reached the controller. Use the logged execution
  identifier and the cluster or daemon's own operational tooling if needed.
- Disjoint pinned affinity is unsupported. The worker environment and backend
  manage affinity. Portable requests reuse staged geometry cache files when
  available unless requested to clear or force preprocessing; a fresh model
  without cache files is rebuilt.
- Remote progress consists of stages. Local QA requires the expected final
  HDF and normal HEC-RAS completion evidence; an incomplete HDF or unsuccessful
  receipt will not be published. Remote logs, DSS updates, geometry products,
  and map exports are not retrieved for publication.
- The workspaces must contain real files and directories. Remote dispatch will
  reject symlinks and junctions rather than dereference them.
