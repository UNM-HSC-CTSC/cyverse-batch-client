# cyverse-batch-client

A small command-line client for submitting and monitoring **batch** analyses in the CyVerse
Discovery Environment (DE) through the [Terrain](https://github.com/cyverse-de/terrain) API,
without going through the DE web interface.

`terrain_batch.py` is a single file that uses only the Python standard library. It defaults to the
SW CACTI deployment (`https://de.swcacti1.salud.unm.edu`, iRODS zone `swcactiZone`).

## Requirements

- Python **3.7 or newer**. No packages to install.
- A DE account.
- Network access to the DE. 

## Setup

Download `terrain_batch.py` (or clone this repo) and make it executable:

```bash
chmod +x terrain_batch.py
./terrain_batch.py --help
```

Check that you can reach the DE (no login needed):

```bash
./terrain_batch.py ping
# expected output: The infinite is attainable with Terrain!
```

### Credentials

The script logs in with your DE username and password. It reads them from `TERRAIN_USER` and
`TERRAIN_PASSWORD`, and prompts for anything that isn't set. To avoid a prompt on every command, set
them once per shell session:

```bash
export TERRAIN_USER=<your DE username>
read -s -p "Password: " TERRAIN_PASSWORD; echo; export TERRAIN_PASSWORD
```

`read -s` keeps the password out of your shell history. Avoid writing it into scripts or dotfiles.

### Using a different DE

`--server` and `--zone` select the DE and its iRODS zone. They go before the command, and default to
the `TERRAIN_SERVER` / `TERRAIN_ZONE` environment variables, then to the SW CACTI values:

```bash
./terrain_batch.py --server https://de.example.org --zone exampleZone apps "word count"
```

The zone is only used to build default paths (`/<zone>/home/<user>/analyses` for results).

The server must use `https://`; plain `http://` is accepted only for `localhost`, for testing against
a local server. The script checks the server's certificate, requires TLS 1.2 or newer, and refuses
redirects, so your password and token are only ever sent to the server you named. If your DE uses a
certificate from a private CA, point `SSL_CERT_FILE` at that CA's certificate.

## Commands

| Command                                | What it does                                                                   |
| -------------------------------------- | ------------------------------------------------------------------------------ |
| `ping`                                 | Check that the DE is reachable (no login)                                      |
| `apps <query>`                         | Search apps; prints id, name and version                                       |
| `describe <app>`                       | Show an app's parameters (with the key to use for each), its resource limits and whether it uses GPUs |
| `submit <app> --name NAME [options]`   | Submit a batch analysis (see below)                                            |
| `status <analysis-id> [--wait]`        | Show an analysis; `--wait` polls until it completes, fails or is canceled      |
| `logs <analysis-id> [--step N] [-n LINES]` | Show the end of each step's stdout/stderr log (default 40 lines, `-n 0` for all) |
| `ls <data-store-folder>`               | List a data store folder, e.g. an analysis's result folder                     |
| `wordcount-demo`                       | Smoke test: runs the DE Word Count app on a small generated file               |

`<app>` is an app **name** (exact match, case-insensitive) or an app id. If a name matches more
than one app, the script lists their ids so you can pick one.

### Submitting an analysis

```bash
./terrain_batch.py submit <app> --name <analysis name> -p KEY=VALUE [-p KEY=VALUE ...] \
  [--cpus N] [--memory GIB] [--disk GIB] [--gpus N] [--output-dir PATH] [--notify] [--wait]
```

**Parameters (`-p`).** Run `describe <app>` to see each parameter's key. A key is the parameter's
argument option without dashes (`--threads` -> `threads`); if it has none, it's the label in
lowercase with dashes (`Input FASTQ Files` -> `input-fastq-files`). The full parameter id also
works. File and folder inputs take data store paths, e.g.
`-p input-fastq-files=/swcactiZone/home/<user>/data/sample.fastq`. Parameters you don't set get
their default values, and the script stops if a required parameter has no value.

**Resources.** These apply to each step of the app:

| Option          | Default                                                  | Notes                                                        |
| --------------- | -------------------------------------------------------- | ------------------------------------------------------------ |
| `--cpus N`      | `4`                                                      | Using more CPU than requested slows the job down; it isn't killed |
| `--memory GIB`  | `16`                                                     | A **hard limit**: a job that uses more is killed immediately |
| `--disk GIB`    | the app's setting                                        | Size of the analysis working directory (minimum 5 GiB)       |
| `--gpus N`      | `1` if the app supports GPUs, otherwise none             | Asking for GPUs on an app without GPU support is an error    |

Memory and disk are whole GiB (`--memory 32` means 32 GiB). Each app sets its own limits, which
`describe` shows. Requests above an app's maximum are lowered to it (the script prints a warning),
and requests below its minimum are raised.

A job killed for using too much memory may leave no error in its logs: the output simply stops.
If that happens, try again with a larger `--memory`.

**Results** go to `/<zone>/home/<user>/analyses/<name>-<timestamp>` unless you pass
`--output-dir`. Everything left in the analysis working directory when the job ends is copied there,
including the `logs/` folder.

**Following up.** `submit` returns as soon as the analysis is submitted, and prints its id and the
command to check on it. You can also follow it in the DE's **Analyses** tab, or:

- `--notify`: the DE emails you as the analysis changes status, e.g. when it completes or fails.
  This is the easiest option for long jobs.
- `--wait`: keep the script running and print status changes until the analysis finishes. It gives
  up after an hour, but the analysis keeps running; `status <id> --wait` picks it up again.

### Checking logs

```bash
./terrain_batch.py logs <analysis-id>            # last 40 lines of each step's stdout and stderr
./terrain_batch.py logs <analysis-id> -n 0       # whole logs
```

Logs are copied to the result folder when the analysis finishes, so `logs` only works after that.
If an analysis fails before its results are copied, there are no logs to show; contact support with
the analysis id.

## Example: Boltz on the batch-cli-gpu app

The **batch-cli** and **batch-cli-gpu** apps are non-interactive versions of CloudShell and
CloudShell GPU: they run two scripts you provide, in order, then save the results.

- **init script** (optional): setup, such as creating a conda environment.
- **run script**: the actual work. It starts with the environment from the init script, so a
  `conda activate` in the init script still applies.

Each script runs in the analysis working directory. Your scripts, and any other inputs you give the
app, are moved to `./inputs/`. Anything your scripts leave in the working directory is copied to the
analysis result folder when the job ends, so write outputs there and put scratch files, caches and
environments under `/tmp`. See the [batch-cli image](https://github.com/UNM-HSC-CTSC/cyverse-cli/tree/main/batch)
for details.

This example runs the [boltz-demo](https://github.com/Jack-42/boltz-demo) protein structure
prediction on a GPU. Its `init.sh` clones the boltz-demo repo and builds a conda environment, and
`run.sh` predicts a structure and writes plots to `output/`.

1. **Upload the scripts to the data store** (see the
   [GoCommands docs](https://learning.cyverse.org/ds/gocommands/) to set up `gocmd`):

   ```bash
   git clone https://github.com/Jack-42/boltz-demo.git
   gocmd put --progress boltz-demo/batch/cyverse-scripts /swcactiZone/home/<user>/
   ```

   This creates `/swcactiZone/home/<user>/cyverse-scripts/` with `init.sh` and `run.sh` in it.

2. **Check the app's parameters:**

   ```bash
   ./terrain_batch.py describe batch-cli-gpu
   ```

3. **Submit it:**

   ```bash
   S=/swcactiZone/home/<user>/cyverse-scripts
   ./terrain_batch.py submit batch-cli-gpu --name boltz-demo \
     -p init=$S/init.sh -p run=$S/run.sh \
     --cpus 4 --memory 16 --disk 32 --notify
   ```

   batch-cli-gpu supports GPUs, so this requests 1 GPU without `--gpus`.

4. **Check on it, then look at the results:**

   ```bash
   ./terrain_batch.py status <analysis-id>        # note "resultfolderid" once it has finished
   ./terrain_batch.py logs <analysis-id>
   ./terrain_batch.py ls <resultfolderid>/output/figures
   gocmd get --progress <resultfolderid>/output .
   ```


**Note:** If download time is a problem for your own jobs, build the environment once, pack it (e.g. with [`conda-pack`](https://conda.github.io/conda-pack/)), upload the archive to the data store, and pass it to the app as an input. Your init script can then unpack it under `/tmp` instead of downloading everything again.

## Troubleshooting

- **`HTTP 401` / `403` on login:** check your username and password. Tokens expire after a short
  time; the script logs in again automatically when that happens during a long `--wait`.
- **The analysis failed:** start with `logs <analysis-id>`. A log that stops without an error usually
  means the job ran out of memory (see `--memory`).
- **The analysis stays in a queued or submitted state:** the resources you asked for (often a GPU)
  may all be in use. It starts once they free up.
- **`<app> is an interactive (VICE) app`:** this script only submits batch apps; launch interactive
  apps from the DE web interface.
