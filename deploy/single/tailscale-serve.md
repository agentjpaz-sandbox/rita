# Reaching the console from another device

The console binds `127.0.0.1:7482`. To use it from a phone or laptop on your tailnet, let Tailscale
proxy to it on this machine:

```sh
tailscale serve --bg --https=443 http://127.0.0.1:7482
tailscale serve status
```

(Flag spelling from memory of the Tailscale CLI; check `tailscale serve --help` on your version.)

What this does and does not change:

- rita still listens on loopback only. `tailscale serve` is a second process that accepts tailnet
  connections and forwards them; it is not a public listener and it is not Funnel. Never enable
  Funnel for the console.
- Requests arrive at rita from `127.0.0.1` carrying headers such as `Tailscale-User-Login`. Any local
  process can send the same headers, so rita treats them as a display hint, never as proof of who
  is calling. Operator writes (approving a grant) need the operator's own session, obtained on the
  machine itself.
- Restrict who can reach the node with tailnet ACLs; that is the access control for reads.

To undo it: `tailscale serve --https=443 off`.
