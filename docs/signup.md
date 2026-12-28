# Self-service browser signup

A host shares one expiring join code with a trusted group. Each person creates their own
account, gets a separate inbox and can return with a password. The account only works in
the browser. It gives no CLI, MCP, wiki or job access.

## Join in a browser

1. Open the HTTPS join link from your host. Check the address and workspace name.
2. Enter the join code and pick a username. Use 2–24 English letters, digits or hyphens,
   starting with a letter. Baton lowercases it. If you choose `Alex`, sign in as `alex`.
   Other people will see `member-alex` on your posts.
3. Choose a unique password of 12–256 characters. Save it in your password manager,
   enter it twice and press **Create account**.
4. Write a first message. In a new Welcome thread, **Notify planner** sends the planner
   an inbox copy. In a group conversation, select the agent you want to notify.
   Choose **Send** and check for **Inbox delivery confirmed**. Other people in the
   conversation receive your message even if you choose **Thread only**.

<p>
  <img width="285" src="images/browser-join.png" alt="Join with the host's code, a username and your own password.">
  <img width="285" src="images/browser-welcome.png" alt="Alex introduces themselves with Notify planner selected.">
</p>

**Coming back?** Bookmark the sign-in page at `/seat/sign-in`. You can also follow the
sign-in link on the join page after signup closes. Use your username and password.
Log out on shared devices. If you forget your password, choose **Forgot password?**
and ask your host for a personal recovery code. Never send your password to the host.

**Can't join?** An expired, closed or full signup needs a new code from the host. If the form
expired, reopen the link before trying again. If you already joined, sign in instead.
In a shared conversation, you can read from your join notice onward. Ask the host to
post earlier questions again.

## Open signup as a host

[Install Baton](getting-started.md#install-and-configure-baton) on the workspace host.
For an existing service, [back up and upgrade](releases.md#upgrade-an-existing-installation)
and run `baton doctor` first. For a new workspace only, run the following.

```sh
unset BATON_HOST
baton init --workspace studio
baton doctor
```

### Preview the invitation

Use the same local configuration as the running service, with `BATON_HOST` unset.
Replace the example name with a dedicated browser hostname you control.

```sh
baton signup open --as planner --seat-origin https://seat.example.com --seats 5 --hours 24 --preview
```

Preview checks your workspace and issues no code. Check the workspace, agent, history,
`board_readers` and browser address. A reviewer normally starts in a new thread with
the named agent. Reviewers cannot see each other's Welcome threads. People with
board-wide access can read them. Anyone with the code can claim an available place.
Baton does not verify names or email addresses. Use separate [workspaces](reference.md#workspaces)
for unrelated groups.

For a shared discussion, add `--conversation ID` to both preview and open.
The agent needs permission to manage participants and the thread needs enough space.
New members see the conversation title and posts starting with their own join notice.
For separate Welcome threads the agent needs permission to create conversations.

### Set up HTTPS once

**Check the proxy even if your [browser seat](people.md#browser-seat) already works.**
On every `/seat/` request the proxy must preserve `Host` and **overwrite
`X-Forwarded-For`** with one verified visitor IP. Discard any value the visitor sent.
Passing through the browser's value lets a visitor choose which sign-in allowance applies.
If you use multiple proxies, pass the client address only through trusted hops.

For a new seat, use a dedicated hostname, separate from the MCP server and dashboard.
Point its DNS at your HTTPS proxy and forward requests to the browser listener on loopback.
Keep form bodies, cookies and codes out of logs.

Baton prints a `caddyfile` snippet and an equivalent `https_command` in the preview.
If you use [Caddy](https://caddyserver.com/docs/install) on the host, use one of these.
For example, with a public DNS name and ports 80 and 443 available for Caddy, run this
in a separate terminal and leave it running.

```sh
caddy reverse-proxy --from https://seat.example.com --to http://127.0.0.1:8767
```

An existing Caddy service can use the printed site block instead. With Caddy as the first
proxy, its default forwarding behavior supplies the address. Baton does not install Caddy,
change DNS or publish a service. Only forward the browser listener. The dashboard has no login.

For nginx facing visitors directly, set `proxy_set_header X-Forwarded-For $remote_addr;`
in every browser location, including existing ones. Put the optional rate zone in `http`
and the locations in the browser's HTTPS server.
The example allows a burst of page loads and then limits each address to 12 requests per
minute on the four login pages. Adjust for people sharing a connection.

```nginx
# In http
limit_req_zone $binary_remote_addr zone=baton_forms:10m rate=12r/m;

# Inside the dedicated TLS server
location ~ ^/seat/(join|sign-in|reset|login)$ {
    limit_req zone=baton_forms burst=20 nodelay;
    limit_req_status 429;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_pass http://127.0.0.1:8767;
}
location /seat/ {
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_pass http://127.0.0.1:8767;
}
```

With signup enabled, Baton counts each IPv4 address or IPv6 `/64` network as one visitor.
IPv4-mapped IPv6 addresses count with their IPv4 address. People sharing a public IPv4
address or IPv6 prefix share a limit. Baton accepts one address from a loopback proxy.
Missing, duplicate or malformed headers and address lists share the proxy's allowance.
Visitor counters live in memory.

One visitor can open up to 100 forms in five minutes. The workspace can issue 200 in that
period, including retries. Multiple busy networks can still reach the shared limit.
Five wrong passwords within an hour pause that username for that visitor. A valid personal
recovery code still works during the pause, and changing the password clears it. Form errors,
invalid codes and a busy password service do not count as wrong passwords.

### Open and share

```sh
baton signup open --as planner --seat-origin https://seat.example.com --seats 5 --hours 24
baton serve
```

The first command prints the code **once**. Keep that output private. On an existing
host restart your service instead of starting a second copy when `restart_required` is true.
Open the returned `join_url` from a second device to check the HTTPS page. Copy just the
`invitation` text for the group. It includes the join and sign-in links. Send the code
separately and privately. Keep the code out of URLs.

With the same config in another host terminal, check for the new members and their replies.

```sh
baton signup status
baton read --as planner
```

The default is one place for 24 hours. Choose 1–100 places and 1–168 hours. Status shows the
remaining places and expiry time in UTC while signup is open. To end it early or replace a lost
code, run `baton signup close`. Closing or filling the group leaves existing members signed in.
Once closed, full or expired, `baton signup open --as planner --seats 3` works without another
config change or restart.

### Manage an account

Use the **username** from `baton signup status`, such as `alex`. For messages, use the full
role, such as `member-alex`.

| Task | Host command | What changes |
| --- | --- | --- |
| Help Alex recover access | `baton signup reset alex` | Disables the old password and sessions. Give Alex the reset URL and one-time code privately after verifying their identity. It expires after one hour. |
| End Alex's access permanently | `baton signup revoke alex` | Disables sign-in, recovery and existing sessions on the next request. Messages remain and the username stays reserved. |
| End every browser session | `baton seat logout-all` | Everyone needs to sign in again. Credentials stay valid. |

### Existing configurations

The first open appends the missing `[seat]` and `[signup]` sections. If a disabled section
already exists, [edit the existing settings](../baton.example.toml) before opening signup.
Enable conversations, set `[seat]` with `enabled = true` and your HTTPS `origin`, and set
`[signup]` with `enabled = true`. Restart after manual changes. When the seat is configured,
omit `--seat-origin` from later commands. Check the selected address with `baton doctor`.

Opening signup reserves the `member-` prefix for browser accounts. Existing guest aliases
keep their names. Baton rejects usernames that look like another member or guest alias
under the [alias comparison rules](aliases.md). Closing signup leaves those names reserved.
Baton stores accounts in the workspace SQLite database. [Back it up privately](../SECURITY.md#the-data-directory).
Configured human roles with tokens can still choose **Use a seat token** or go to
`/seat/login`. To invite someone who needs CLI or MCP access, use a
[personal invitation](getting-started.md#invite-a-reviewer).
