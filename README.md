# encore

encore is a simple and elegant web ui for chatting with local llms

learn more at https://encore.auri.lol

i'll write more about this sometime 
## coding agents

encore can do coding tasks on your other devices (laptop, server, raspberry pi, vm, container).
open **Coding agents → Add a device** in the dashboard and run the one-line command it gives you on
the device. the agent is a single python file with no dependencies; the model keeps running on the
encore server. see [agent/README.md](agent/README.md) for details.

## the browser

with web access on, chats, background tasks and coding agents can use a real browser: they open pages,
click, type into forms and switch tabs, and each step shows up in the reply. press the browser button
at the top right to watch it live and take over: click, scroll and type in the view, or use its address
bar and tabs. that's how you sign in to a site for the agent (it's told never to type passwords
itself). each user gets their own browser, and its sign-ins are kept when it closes after 15 minutes
unused.

the browser runs on the encore server, not on your device, so `localhost` in it is the server. to check
a dev server on one of your devices, have it listen on all interfaces and open it by the device's
address. only admins' browsers can open private and local addresses.

the docker image includes it (headless chromium, about 300 MB; build with
`--build-arg INSTALL_BROWSER=false` to leave it out). without docker, install it with
`python -m playwright install --with-deps chromium`.

## two-factor login

turn it on under **Settings → Account**. it works with any authenticator app and asks for a code when
you log in. save the recovery codes it shows you: each one works once if you lose your phone. an admin
can turn it off for another user, and if nobody can get in, turn it off on the server:

```
docker compose exec encore python -m backend.twofactor off <username>
```

without docker, run the `python` part in the encore folder.

## backups

every night after 3 am, encore copies its database and the key for saved api keys into `data/backups` and
keeps the last 7. those are on the same disk, so also download one now and then under **Settings →
Account** (admins only). a download adds generated images. browser sign-ins aren't in any backup.

to restore, pick a nightly copy or upload a file there, then restart encore:

```
docker compose restart encore
```

the current data is saved first, and everyone has to log in again. a backup holds everyone's chats and
api keys, so keep it private. on windows, saved api keys only work on the computer that made the backup.

## reviews

the old check-in agent is gone. to review your recent work, create a scheduled task under
**Tasks** — e.g. "look over my recent chats and tasks and tell me what needs finishing". for
email, connect an IMAP MCP server so a task can read your inbox.

## power, cost and the prompt cache

the usage page shows how long your gpu spent answering, the energy it drew, what that cost in
electricity, and what the same tokens would have cost on a cloud api (set both prices under
**measuring & prices**). power is read from this server's gpu, or from a paired computer's
(encore agent 1.2 or newer) — by default the one picked under gpu sharing. only models on this
machine or your local network are metered.

it also shows how much of each prompt your model server had already processed. encore keeps
every request an exact extension of the last one, so servers that cache prompts (llama.cpp,
vllm, sglang) only read what's new, and while you type in a chat or coding session it has the
server read the conversation so far, so the reply starts at once. that's only done for local
models: a cloud api would charge for it.

## sharing your gpu with buddies

encore can lend your model servers to friends who also run encore, and borrow theirs. open
**Settings → Sharing**, turn it on, pick the connections to share, and set your away hours. buddies can
ask for your GPU at any time, and you get a notification to approve or deny. during your away hours an
unanswered request is approved by itself after 30 seconds (you can change that, or turn it off). outside
them it waits for you, unless you give those a wait of their own. an approval doesn't run out: the buddy
keeps access until you press **End access** (or remove them), and then they ask again.

encore can also tell when you've stepped away: pick a computer running the encore agent under **Away from
your computer**. while a request waits, encore asks it how long since the last keyboard or mouse input (the
system's own idle timer: windows, macOS, and linux on wayland via idle notifications or on X11/GNOME) and
how busy its CPU, GPU and disks are. no input for a while, or a locked screen, counts like away hours; a
busy computer (a game, a render, your own model use) holds automatic approvals until it calms down. it
never reads what you type, and only checks while a request waits (or while you look at the setting).

what a buddy gets: the OpenAI chat API for the models you picked, and nothing else. that's served on its
own port, apart from encore's app, so they can't reach your chats, files, devices or coding agents. encore
doesn't keep their prompts or replies, only who used it, when and how many tokens. each side keeps the
other's key secret (hashed on your side, encrypted on theirs). their prompts do run on your machine, and
yours on theirs, so share with people you trust. a model on someone else's server is also what drives
your coding agent when you pick it, so keep an approval mode on for those sessions.

**the network.** docker compose comes with an optional Tailscale sidecar, `encore-share`. it's a
separate Tailscale node that only serves encore's sharing gateway, apart from any Tailscale already on
your machine. encore reaches buddies through it.

1. make an auth key in the Tailscale admin console (Settings → Keys). you can use your own tailnet, or
   a separate one just for sharing.
2. put it in a `.env` file next to `docker-compose.yml`: `TS_AUTHKEY=tskey-auth-…`
3. start it: `docker compose --profile share up -d`
4. share the `encore-share` machine with each buddy (Tailscale admin console → Machines → `encore-share`
   → Share). they accept it, and share their `encore-share` with you the same way. a shared machine
   only gives access to that one machine, not to the rest of either tailnet.
5. in **Settings → Sharing**, **Invite a buddy** and send them the invite. they paste it under **Add a
   buddy's invite**. if they share too, you get theirs at the same time. your buddy's models then show
   up in your model picker, like any other connection.

on a tailnet of your own, you can keep the sidecar from reaching your other machines with an ACL. tag
it (`TS_EXTRA_ARGS=--advertise-tags=tag:encore-share`), and only allow traffic *to* it. a group can also
run one tailnet or a Headscale server for everyone's sidecars (`TS_EXTRA_ARGS=--login-server=https://…`).
without the sidecar, set the address buddies reach you at in Settings → Sharing, and set
`ENCORE_SHARE_PORT` (outside docker compose) to run the gateway.
