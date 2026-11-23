{ pkgs }:

let
  # dbus-next is pure Python and has no GLib/GTK closure; PyGObject is available in
  # nixpkgs, but pulling it in for a small service buys nothing.
  python = pkgs.python3.withPackages (ps: [ ps.dbus-next ]);
  daemon = pkgs.writeScriptBin "proxy-suite-dbus" (
    "#!${python}/bin/python3\n" + builtins.readFile ./proxy-suite-dbus/proxy_suite_dbus.py
  );
in
pkgs.runCommand "proxy-suite-dbus-1" { } ''
  install -Dm755 ${daemon}/bin/proxy-suite-dbus "$out/bin/proxy-suite-dbus"
  # The same source is importable for the unit tests (PYTHONPATH).
  install -Dm644 ${./proxy-suite-dbus/proxy_suite_dbus.py} "$out/lib/proxy-suite-dbus/proxy_suite_dbus.py"
''
