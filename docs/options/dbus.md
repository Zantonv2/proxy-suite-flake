# services.proxy-suite.dbus

A typed D-Bus API for desktop front ends such as Noctalia.

Part of the [proxy-suite options reference](./index.md).

## Options

- dbus
  - [enable](#services-proxy-suite-dbus-enable)
  - [package](#services-proxy-suite-dbus-package)
  - [bus](#services-proxy-suite-dbus-bus)
  - [busName](#services-proxy-suite-dbus-busname)
  - [includeTunInventory](#services-proxy-suite-dbus-includetuninventory)
  - [objectPath](#services-proxy-suite-dbus-objectpath)
  - [refreshInterval](#services-proxy-suite-dbus-refreshinterval)
  - [schemaVersion](#services-proxy-suite-dbus-schemaversion)
  - [serviceName](#services-proxy-suite-dbus-servicename)
  - [testTimeoutMs](#services-proxy-suite-dbus-testtimeoutms)

<a id="services-proxy-suite-dbus-enable"></a>
## services\.proxy-suite\.dbus\.enable

Serve io\.github\.FUFSoB\.ProxySuite on the system or session bus\. Off by default\.

Read-only calls need no privileges; Pin and SetMode require root or the routing
userControl scope, the Set\* switches the services scope, and Test any userControl
group\. Test is a direct TCP/TLS probe from outbound-endpoints\.json, not a Clash API call\.
See docs/dbus-draft\.md\.

**Type:** boolean\
**Default:** `false`

<a id="services-proxy-suite-dbus-package"></a>
## services\.proxy-suite\.dbus\.package

The D-Bus daemon package; it must install bin/proxy-suite-dbus\. The default is
built from pkgs/proxy-suite-dbus\.nix with python3 + dbus-next, chosen over
pydbus/PyGObject to keep GLib out of a service that only needs D-Bus and sockets\.

**Type:** package\
**Default:** `pkgs.callPackage ../../pkgs/proxy-suite-dbus.nix { }`\
**Example:** `pkgs.callPackage ./dbus-daemon.nix { }`

<a id="services-proxy-suite-dbus-bus"></a>
## services\.proxy-suite\.dbus\.bus

Bus to own busName on\. system is the production choice: one root daemon can read
the root-only runtime files and drive systemctl\. session is for rootless hosts,
where the caller is already the owning user\.

**Type:** one of “system”, “session”\
**Default:** `"system"`

<a id="services-proxy-suite-dbus-busname"></a>
## services\.proxy-suite\.dbus\.busName

D-Bus name to own\. Keep the default for the contract; a suffix is useful for a
second instance on a private bus during development\. The interface name stays
io\.github\.FUFSoB\.ProxySuite either way\.

**Type:** string matching the pattern \[A-Za-z_]\[A-Za-z0-9_]\*(\[\.]\[A-Za-z_]\[A-Za-z0-9_]\*)+\
**Default:** `"io.github.FUFSoB.ProxySuite"`\
**Example:** `"io.github.FUFSoB.ProxySuite.Dev"`

<a id="services-proxy-suite-dbus-includetuninventory"></a>
## services\.proxy-suite\.dbus\.includeTunInventory

Read \<runtimeDir>/proxy-suite-tun/outbounds\.json and
\<runtimeDir>/proxy-suite-per-app-tun/outbounds\.json alongside the socks
inventory\. This is what makes Outbounds() useful on a TUN-only host, where the
CLI’s inventory is empty\.

**Type:** boolean\
**Default:** `true`

<a id="services-proxy-suite-dbus-objectpath"></a>
## services\.proxy-suite\.dbus\.objectPath

Object path of the manager interface\.

**Type:** string matching the pattern /\[A-Za-z0-9_/]\*\
**Default:** `"/io/github/FUFSoB/ProxySuite"`

<a id="services-proxy-suite-dbus-refreshinterval"></a>
## services\.proxy-suite\.dbus\.refreshInterval

Seconds between status refreshes, and the floor between two PropertiesChanged
signals\. A change found by a method call is cached immediately and announced by
the next refresh\.

**Type:** positive integer, meaning >0\
**Default:** `5`

<a id="services-proxy-suite-dbus-schemaversion"></a>
## services\.proxy-suite\.dbus\.schemaVersion

Value of the SchemaVersion property and of every payload’s schemaVersion\. Bump
only for a breaking JSON change; additive fields keep the number\. The D-Bus
signature is versioned by the interface name instead (docs/dbus-draft\.md)\.

**Type:** integer between 1 and 1000 (both inclusive)\
**Default:** `1`

<a id="services-proxy-suite-dbus-servicename"></a>
## services\.proxy-suite\.dbus\.serviceName

Name of the unit declared under services\.proxy-suite\.internal\.services\.

**Type:** string matching the pattern \[A-Za-z0-9@_\.-]+\
**Default:** `"proxy-suite-dbus"`

<a id="services-proxy-suite-dbus-testtimeoutms"></a>
## services\.proxy-suite\.dbus\.testTimeoutMs

Timeout for one direct-probe test (the TCP handshake, and the TLS handshake when the
port speaks TLS), in milliseconds\. Matches proxy-ctl proxy outbounds test --ping;
there is no URL-delay probe\.

**Type:** integer between 100 and 120000 (both inclusive)\
**Default:** `3000`
