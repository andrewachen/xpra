# ![Ubuntu](../images/icons/ubuntu.png) Building DEB packages

The debian packaging files can be found here: [packaging/debian](https://github.com/Xpra-org/xpra/blob/master/packaging/debian).

Debian and Ubuntu also ships xpra packages, though their _stable_ versions are completely out of date, broken and unsupported, [they should not be used](https://github.com/Xpra-org/xpra/wiki/Distribution-Packages).

For general information, see [building](README.md).

<div class="docs-section-heading" markdown="1">

## Build requirements

</div>
The easiest way to install the build dependencies
is using the `dev-env` build subcommand which will honour setup arguments. ie:
```shell
./setup.py dev-env --minimal --with-openh264
```
_(available in xpra v6.1 onwards)_


Alternatively, you can install these sets yourself:
<details markdown="1">
  <summary>Common dependencies</summary>

To be able to run xpra, you are likely to need:
```shell
apt-get install xvfb python3-cairo python3-gi-cairo \
    python3-opengl python3-pil
```
</details>
<details markdown="1">
  <summary>X11</summary>

```shell
apt-get install libx11-dev libxtst-dev libxcomposite-dev libxdamage-dev libxres-dev \
                libxkbfile-dev \
                python3-dev \
                pandoc \
                libsystemd-dev \
                liblz4-dev
```

These X11 utilities are usually required at runtime:
```shell
apt-get install xauth x11-xkb-utils
```
</details>
<details markdown="1">
  <summary>GTK3</summary>

GTK3 toolkit for the server and GUI client:
```shell
apt-get install libgtk-3-dev python3-dev python3-cairo-dev python-gi-dev cython3
```
</details>

### Optional:
<details markdown="1">
  <summary>Extra codecs</summary>

See [picture codecs](../Usage/Encodings.md)
Basic picture codecs
```shell
apt-get install libturbojpeg-dev libwebp-dev python3-pil
```
for video support (x264 and vpx)
```shell
apt-get install libx264-dev libvpx-dev yasm
```
for using [NVENC](../Usage/NVENC.md)
```shell
apt-get install libnvidia-encode1 python3-numpy
```
</details>

<details markdown="1">
  <summary>HTML5 client</summary>

for more details, see [html5 client](https://github.com/Xpra-org/xpra-html5)
```shell
apt-get install uglifyjs brotli libjs-jquery libjs-jquery-ui gnome-backgrounds
```
</details>

<details markdown="1">
  <summary>Client OpenGL acceleration</summary>

[OpenGL](../Usage/Client-OpenGL.md)
```shell
apt-get install python3-opengl
```
</details>

<details markdown="1">
  <summary>Network layer</summary>

For more details, see [network](../Network/README.md).
```shell
apt-get install python3-dbus python3-cryptography \
                python3-netifaces python3-yaml
```
[SSH](../Network/SSH.md):
```shell
apt-get install openssh-client sshpass python3-asyncssh python3-paramiko
```
</details>

<details markdown="1">
  <summary>misc extras</summary>

python libraries:
```shell
apt-get install python3-setproctitle python3-xdg
```
X11:
```shell
apt-get install libpam-dev quilt xserver-xorg-dev xutils-dev xserver-xorg-video-dummy xvfb keyboard-configuration
```
</details>

<details markdown="1">
  <summary>authentication modules</summary>

For more details, see [authentication](../Usage/Authentication.md).
```shell
apt-get install python3-kerberos python3-gssapi
```
</details>

<details markdown="1">
  <summary>audio forwarding</summary>

See [audio](../Features/Audio.md) support and codecs
```shell
apt-get install gstreamer1.0-pulseaudio gstreamer1.0-alsa \
                gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
                gstreamer1.0-plugins-ugly
```
</details>

<details markdown="1">
  <summary>printer forwarding</summary>

See [printing](../Features/Printing.md)
```shell
apt-get install cups-filters cups-common cups-pdf python3-cups
```
</details>

<div class="docs-section-heading" markdown="1">

## Local Installation

</div>

Please make sure to remove any packages before installing from source.
```shell
./setup.py install --prefix=/usr --install-layout=deb
# the executable scripts may have been mangled, so overwrite them:
cp fs/bin/* /bin/
```
You may also need to `export SETUPTOOLS_USE_DISTUTILS=stdlib`

<div class="docs-section-heading" markdown="1">

## DEB Packaging

</div>
Install the packaging tools
```shell
apt-get install devscripts build-essential lintian debhelper pandoc
```

Build DEBs
```shell
./setup.py package
```

Or manually:
```shell
git clone https://github.com/Xpra-org/xpra
cd xpra
debuild -us -uc -b
```
This builds fresh packages from git master.
You can also use other branches, tags or download a [source snapshot](https://xpra.org/src/) instead.

### achen builds (docker)

The production debs on this rig are built with `tests/docker/build-deb.sh`
(Docker images defined by `tests/docker/Dockerfile.nvenc` + `Dockerfile.deb`,
persistent build cache in `build-deb-cache/`, output in `build-deb-out/`):

```shell
./tests/docker/build-deb.sh           # builds the deb set in build-deb-out/
./tests/docker/build-deb.sh --deploy  # plus sudo dpkg -i build-deb-out/xpra*_<version>_amd64.deb
```

Install the full set with the glob `build-deb-out/xpra*_<version>_amd64.deb`
(no underscore after `xpra`: `xpra_*` matches only the meta-package, whose
`Depends` pin the sub-packages at the same version).

Version strings are `1:8.0-achen-<utc-stamp>+<git-sha>~<dist>`; the epoch
makes achen builds sort above every epoch-less package (including xpra.org
repo packages), and the UTC stamp keeps successive builds ordered. When
copying a version out of `dpkg-query` or `dpkg-deb -f`, remember the `.deb`
filenames omit the `1:` epoch, so paste glob patterns without it
(`xpra*_<version>_amd64.deb`). The deb image needs a rebuild
(`docker rmi xpra-deb-build xpra-nvenc-build`) after editing either
Dockerfile.

**Bundled QUIC runtime venv:** noble ships `python3-aioquic 0.9.25`, which is
too old for the 8.x QUIC transport, so the build bundles wheels
(`aioquic>=1.9.0,<2.0.0`, `cryptography>=48`, `pip` and their transitive
dependencies, resolved by `pip wheel` in the build container) into
`xpra-common` under `/usr/share/xpra/venv-wheels/`. On every configure,
`xpra-common.postinst` rebuilds `/usr/lib/xpra-venv` from scratch in a
staging directory (`/usr/bin/python3 -m venv --system-site-packages
--without-pip`, so no `python3-venv` dependency), installs the exact bundled
wheel set offline with the bundled pip wheel (`--no-index --find-links
--ignore-installed` - a plain range install would be satisfied by the venv's
or the distro's older copies), then swaps it into place by renaming the
previous venv aside and renaming the staging venv in (rename-based, but
there is a microsecond window between the two renames). Failure is
fail-open: the previous venv is kept and a warning is printed. The `xpra`
and `xpra_launcher` entrypoints exec that venv's interpreter when it
exists, so the QUIC code always runs against the bundled versions while
every other module (gi, cairo, ...) keeps loading from the system; code
that maps `sys.prefix` to system-config and system-data locations
(`xpra.common.get_system_prefix`) treats the venv prefix as the distro
prefix, so generated SSL certs and ssh config stay under `/etc` while xkb
rules and xdg data stay under `/usr`. A venv swap only affects processes
started after it: running sessions keep their already-loaded modules until
they are restarted, which is why package configuration (which replaces the
venv in place) must not happen while xpra processes are running - stop
them before configure and start them after validation, as the deploy
procedure does. The deb's `python3-cryptography` Recommends stays
unversioned and is a fallback only. If a swap is ever interrupted between
the two renames, restore the previous venv from `/usr/lib/xpra-venv.old`
(or remove the partial `/usr/lib/xpra-venv.new`) before starting xpra.

**Rollback artifacts:** `build-deb-rollback/` (next to the repo checkout)
holds preserved deb sets; each deployed set lives in its own versioned
snapshot subdir (e.g. `build-deb-rollback/6.4.5-achen-9ecf72cc53~noble/`)
with its own `SHA256SUMS`, and the snapshot's `SHA256SUMS` is validated
before `build-deb-out/` is cleared. Once `build-deb-rollback/` exists, the
build script fails closed: if `build-deb-out/` still contains any debs (a
rebuild wipes `build-deb-out/`, and those are the currently deployed
build), the rebuild refuses to run until they are snapshotted into their
versioned subdir or deleted explicitly. Note `--deploy` leaves the debs in
`build-deb-out/`, so clearing it is a manual step after installing.

**Verification** (pre-install gate, before the deb touches the live
system): production installs use build → verify the built set → manual
`dpkg -i`; `--deploy` (build + install in one step) bypasses the gate and
is not for production. The verification itself must run in a disposable
container or chroot - a bare `dpkg-deb -x` tree on the host does not
redirect the absolute `/usr/...` paths in the postinst and entrypoints
(the rig procedure that works without root combines the extracted tree
with a path-rooted copy of the postinst and `XPRA_VENV_DIR`). Drive every
check through that installed `/usr/bin/xpra` entrypoint, so the venv
re-exec path is exercised. At minimum: the deb's venv must be the aioquic
provider for the QUIC stack:

```shell
/usr/lib/xpra-venv/bin/python3 -c "import aioquic, cryptography; \
    print(aioquic.__version__, cryptography.__version__)"
# expect: 1.9.x  >= 48 - not the distro's 0.9.25 / 42.x
```

and a QUIC session driven through the installed `/usr/bin/xpra` entrypoint
must get a `VERIFY OK` TLS handshake, answer `xpra info` (with the expected
`build.commit`), survive `xpra control <display> reload-ssl`, and forward
audio. Under the same installed entrypoint, also verify that xkb rules,
xdg data and ssh config paths resolve OUTSIDE the venv
(`xpra.common.get_system_prefix` sites), and include an
upgrade-with-existing-runtime case - a clean install alone never exercises
the venv replacement and fallback behavior.
