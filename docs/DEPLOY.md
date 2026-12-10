# Deploying to an always-on Mac

The daemon belongs on a machine that never sleeps. A sleeping laptop cannot see
your phone on the network, and presence detection going blind is exactly the
failure that makes the purifiers run while you are out.

## 0. Remote login on the server Mac

System Settings → General → **Sharing** → turn on **Remote Login**. Click the
ⓘ next to it and set *Allow access for* to **Only these users**, with just your
own account. Leave "Allow full disk access for remote users" off.

Or, in a terminal on that machine:

```sh
sudo systemsetup -setremotelogin on
systemsetup -getremotelogin          # -> Remote Login: On
```

Then install a key from your own machine so scripts never prompt:

```sh
ssh-keygen -t ed25519 -C breathe -f ~/.ssh/id_ed25519_home   # if you have no key
ssh-copy-id -i ~/.ssh/id_ed25519_home.pub <user>@<server-ip>
```

and an alias in `~/.ssh/config`:

```
Host home
    HostName <server-ip>
    User <user>
    IdentityFile ~/.ssh/id_ed25519_home
    ServerAliveInterval 30
```

Give the server a DHCP reservation on your router so its address stops moving.

## 1. Python on an older Intel Mac

`uv` may not be installed there: `curl -LsSf https://astral.sh/uv/install.sh | sh`.

On an Intel Mac the venv resolves x86_64 wheels. Let `uv` pick the Python
(`--managed-python`) rather than whatever `python3` happens to be, or
`cryptography` can end up building from source. `pyproject.toml` pins
`cryptography<49` because 49+ ships no wheel for an older macOS Python's
platform tag.

## 2. Install

```sh
ssh home 'git clone <repo-url> ~/breathe'
ssh home 'cd ~/breathe && uv venv --python 3.12 --managed-python && uv pip install -e .'
```

## 3. Configure

The config holds the device tokens, so copy it rather than regenerating it:

```sh
ssh home 'mkdir -p ~/.config/breathe'
scp ~/.config/breathe/config.toml home:.config/breathe/config.toml
ssh home 'chmod 600 ~/.config/breathe/config.toml'
```

Check from there: the purifiers and the phone must be reachable *from that
machine*, which means the same subnet. Behind a double NAT (an ISP router in
front of your own), a server on the outer network cannot see devices on the
inner one.

```sh
ssh home '~/breathe/.venv/bin/breathe discover'
ssh home '~/breathe/.venv/bin/breathe once --dry-run'
```

## 4. Run it

```sh
ssh home '~/breathe/scripts/install.sh'
ssh home 'tail -f ~/Library/Logs/breathe.log'
```

Leave `dry_run = true` for the first day or two. The log and `breathe log`
show exactly what it *would* have done, which is the cheapest way to find out
whether the thresholds suit your rooms.

## 5. Keep it awake

```sh
sudo pmset -a sleep 0 disablesleep 1
ssh home 'pmset -g | grep -E "^ *sleep|SleepDisabled|womp"'
```

Check again after OS updates. If `sleep` is ever non-zero, presence detection
goes blind.
