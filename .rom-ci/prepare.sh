#!/usr/bin/env bash
set -euo pipefail
packages=(openssh-server git-lfs rsync distcc tmux zstd)
if [[ "$NODE" == 0 ]]; then
    packages+=(nano bc bison build-essential ccache curl flex g++-multilib gcc-multilib
      gperf imagemagick lib32z1-dev libc6-dev-i386 libelf-dev libncurses-dev
      libssl-dev libxml2-utils lzop pngcrush python-is-python3 schedtool
      squashfs-tools unzip xsltproc zip zlib1g-dev)
    if (( NODES > 1 )); then packages+=(fuse3 sshfs mergerfs); fi
fi
sudo env DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 -qy update
sudo env DEBIAN_FRONTEND=noninteractive apt-get -qy --no-install-recommends install "${packages[@]}"
# SSH is the only transport for distcc. No listening distccd.
sudo systemctl stop distcc.service || true
sudo mkdir -p /run/sshd
mkdir -p "$HOME/.rom" "$HOME/rom-disk" "$HOME/android" "$HOME/.ssh"
chmod 700 "$HOME/.rom" "$HOME/.ssh"
git config --global user.name "ROM Builder"
git config --global user.email "rom@localhost"
git config --global color.ui false
git lfs install --skip-repo
if (( NODE <= 3 )); then
    curl -fsSL --retry 3 'https://gerrit.googlesource.com/git-repo/+/16f1a021f00cb62b8cc8b46e60b4a62060a37dac/repo?format=TEXT' | base64 -d > "$HOME/.rom/repo"
    echo "d5a78beb87231cadcab6cf40a4db7ea563db70e67a21c249c99090fed6b448a7  $HOME/.rom/repo" | sha256sum -c -
    sudo install -m755 "$HOME/.rom/repo" /usr/local/bin/repo
fi
cp .rom-ci/{tools.py,network.py,cc-wrapper} "$HOME/.rom/"
chmod 755 "$HOME/.rom/cc-wrapper" "$HOME/.rom/tools.py"
for tool in rom-check rom-sync rom-space rom-enable-clang rom-attach rom-done; do
    sudo ln -s "$HOME/.rom/tools.py" "/usr/local/bin/$tool"
done
if [[ "$NODE" == 0 && "$NODES" -gt 1 ]]; then
    cat >> "$HOME/.bashrc" <<'RC'

rom-clang() {
    /usr/local/bin/rom-enable-clang "$@" && export CC_WRAPPER="$HOME/.rom/cc-wrapper" CXX_WRAPPER="$HOME/.rom/cc-wrapper"
}
RC
fi
