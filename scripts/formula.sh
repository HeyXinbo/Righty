#!/usr/bin/env bash
set -euo pipefail
version=$1
name=righty-macos-aarch64
sha=$(awk -v name="$name" '$2==name {print $1}' dist/manifest.txt)
[[ ${#sha} == 64 ]]
cat <<RUBY
class Righty < Formula
  desc "Get the right agent for the job in Codex"
  homepage "https://github.com/HeyXinbo/Righty"
  version "$version"
  url "https://github.com/HeyXinbo/Righty/releases/download/v$version/$name"
  sha256 "$sha"
  depends_on :macos
  depends_on arch: :arm64

RUBY
cat <<'RUBY'
  def install
    bin.install Dir["righty-*"].first => "righty"
  end

  def caveats
    <<~EOS
      Run righty sync after installation or upgrade to refresh the plugins and Mac mobile bridge.
      Run righty uninstall --mobile-only before brew uninstall righty to remove the mobile login item, app and pairing data.
    EOS
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/righty version")
  end
end
RUBY
