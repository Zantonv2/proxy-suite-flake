# winws2 presets for proxy-suite zapret2 (nfqws2)

The 22 `winws2.exe` `.bat` presets in this directory, converted to nfqws2 profiles for
proxy-suite's `services.proxy-suite.zapret.zapret2`. Integration is option (b): each preset
is a value for the existing `profiles` / `blobs` / `ports` options, not a new
`strategySource` or module option. They are plain data: importing them does nothing, and
`strategySource` still defaults to `nfqws2-keenetic`. You opt in by assigning one preset
to those options:

```nix
let
  winws2 = import ./zapret2-profiles;
in
{
  services.proxy-suite = {
    enable = true;
    zapret = {
      enable = true;
      engine = "zapret2";
      # profiles + blobs + ports, the three options a profile set takes.
      zapret2 = winws2.presets."general-ALT13";
    };
  };
}
```

The preset only sets `profiles`, `blobs` and `ports`. Keep other settings, for example
`zapret2.autoHostlist`, alongside it:

```nix
services.proxy-suite.zapret.zapret2 =
  (import ./zapret2-profiles).presets."general" // {
    autoHostlist.failThreshold = 5;
  };
```

Both the global and the per-app zapret2 instance use these profiles. In the per-app
instance the `<HOSTLIST>` marker expands to the excludes alone (every site its apps name
is taken), as for any other `zapret2.profiles`.

## Preset selection

| `.bat` | preset key | profiles |
| --- | --- | --- |
| `general.bat` | `"general"` | 5 |
| `general (ALT).bat` | `"general-ALT"` | 5 |
| `general (ALT2).bat` | `"general-ALT2"` | 5 |
| `general (ALT3).bat` | `"general-ALT3"` | 5 |
| `general (ALT4).bat` | `"general-ALT4"` | 5 |
| `general (ALT5).bat` | `"general-ALT5"` | 3 |
| `general (ALT6).bat` | `"general-ALT6"` | 5 |
| `general (ALT7).bat` | `"general-ALT7"` | 5 |
| `general (ALT8).bat` | `"general-ALT8"` | 5 |
| `general (ALT9).bat` | `"general-ALT9"` | 5 |
| `general (ALT10).bat` | `"general-ALT10"` | 5 |
| `general (ALT11).bat` | `"general-ALT11"` | 5 |
| `general (ALT12).bat` | `"general-ALT12"` | 5 |
| `general (ALT13).bat` | `"general-ALT13"` | 5 |
| `general (EXP).bat` | `"general-EXP"` | 5 |
| `general (FAKE TLS AUTO).bat` | `"general-FAKE-TLS-AUTO"` | 5 |
| `general (FAKE TLS AUTO ALT).bat` | `"general-FAKE-TLS-AUTO-ALT"` | 5 |
| `general (FAKE TLS AUTO ALT2).bat` | `"general-FAKE-TLS-AUTO-ALT2"` | 5 |
| `general (FAKE TLS AUTO ALT3).bat` | `"general-FAKE-TLS-AUTO-ALT3"` | 5 |
| `general (SIMPLE FAKE).bat` | `"general-SIMPLE-FAKE"` | 5 |
| `general (SIMPLE FAKE ALT).bat` | `"general-SIMPLE-FAKE-ALT"` | 5 |
| `general (SIMPLE FAKE ALT2).bat` | `"general-SIMPLE-FAKE-ALT2"` | 5 |

## What the conversion changes

* `--wf-tcp-out` / `--wf-udp-out` become `ports.tcp` (`80,443,2053,2083,2087,2096,8443`)
  and `ports.udp` (`443,19294-19344,50000-50100`). `%GameFilterTCP%` / `%GameFilterUDP%`
  are host-specific: their profiles are dropped. Add the ports you need with
  `zapret2.ports.extraTcp` / `extraUdp` and a profile of your own (or use the `TCP Bypass`
  profile `general-ALT5` keeps).
* `--lua-init=blobs.lua` is dropped: the runtime loads zapret2's own
  `zapret-lib.lua` / `zapret-antidpi.lua` / `zapret-auto.lua`. The blobs the presets name
  are supplied through `zapret2.blobs`, which resolves a name to zapret2's `files/fake`:

  | Windows blob | Linux file |
  | --- | --- |
  | `tls_google`, `tls_sferum`, `tls_sochi_park`, `tls_4pda` | `tls_clienthello_www_google_com.bin` |
  | `fake_default_tls` | built into nfqws2, no `--blob` |
  | `quic_google` | `quic_initial_www_google_com.bin` |
  | `quic_4pda` | `quic_initial_rutracker_org.bin` |
  | `stun`, `stun2`, `ACTIVE_GAME` | `stun.bin` |
  | `ACTIVE_DISCORD` | `discord-ip-discovery-with-port.bin` |
  | `zero4` | literal `0x00000000` in the profile |
  | `zero256` | `zero_256.bin` |

  The `tls_*` aliases all point at a 681-byte ClientHello, enough for every
  `seqovl_pattern` (the presets use 480-681). `tls_sferum` on `--payload=http_req` is
  therefore a TLS-shaped fake, as the original name suggests.
* The Windows `list-general.txt` / `list-general-user.txt` / `list-exclude*.txt` /
  `ipset-exclude*.txt` arguments become `<HOSTLIST>`. At runtime it expands to
  zapret2's pinned (`zapret2.domains`), learned (`zapret-hosts-auto.txt`), user
  (`zapret-hosts-user.txt`) and excluded lists, plus `domains`/`excludeDomains`.
  nfqws2's own autohostlist still learns, as `autoHostlist.enable` defaults to true.
* `list-google.txt` becomes a fixed `--hostlist-domains=` YouTube/Google set.
  `discord.media` is already a fixed domain list in the `.bat`.
* `IP Bypass Quic` / `IP Bypass TLS` are dropped: they filter on `ipset-all.txt`, an
  address list this module does not ship. `zapret2.proxyFallback` and its `ps_syn`
  profile cover addresses blocked outright; a custom profile can add `--ipset=` with an
  absolute path.
* `--name=...` is dropped. Profile strings are word-split by the launcher, so a name with
  spaces would break the command line (nfqws2 names profiles by position anyway).
* With custom `profiles`, the `nfqws2-keenetic` source's own profiles and its
  detect.lua learning / `stallRotation` do not apply (`runtime.nix` gates them on
  `profiles == null`). The `nfqws2-keenetic` blobs (`quic_initial`,
  `tls_clienthello`) are still loaded, so a hand-written profile can use them too.

## Regenerating

`presets.nix` is generated; edit `convert-bats.py`, then:

```sh
python3 zapret2-profiles/convert-bats.py
nixfmt zapret2-profiles/*.nix
```

All 22 presets were checked with the packaged `nfqws2 --dry-run` (the same validation
proxy-suite's own zapret2 check runs), plus the module evaluation below.

## Checking that a preset is selectable

```sh
nix eval --impure --json --expr '
  let
    flake = builtins.getFlake (toString ./.);
    presets = import ./zapret2-profiles;
    eval = import ./nix/checks/lib.nix {
      pkgs = flake.inputs.nixpkgs.legacyPackages.x86_64-linux;
      system = "x86_64-linux";
      inherit (flake.inputs) nixpkgs;
      proxySuiteModule = flake.outputs.nixosModules.default;
      serverModule = flake.outputs.nixosModules.server;
      zapret = flake.inputs.zapret;
    };
    fixture = eval.evalProxySuite [
      eval.baseModule
      {
        services.proxy-suite.zapret = {
          enable = true;
          engine = "zapret2";
          zapret2 = presets.presets."general-ALT13";
        };
      }
    ];
  in
  fixture.config.services.proxy-suite.zapret.zapret2'
```

The same fixture in the branch's validation run shows `profiles` with five entries,
`blobs` with eleven names and `ports` set from the `.bat` file.
