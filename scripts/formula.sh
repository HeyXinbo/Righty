#!/usr/bin/env bash
set -euo pipefail
version=$1
cat <<RUBY
class Righty < Formula
  desc "Get the right agent for the job in Codex"
  homepage "https://github.com/HeyXinbo/Righty"
  version "$version"
RUBY
for os in macos linux; do
  echo "  on_$os do"
  if [[ $os == macos ]]; then echo "    depends_on arch: :arm64"; fi
  for arch in aarch64 x86_64; do
    if [[ $os == macos && $arch == x86_64 ]]; then continue; fi
    name=righty-$os-$arch
    sha=$(awk -v name="$name" '$2==name {print $1}' dist/manifest.txt)
    [[ ${#sha} == 64 ]]
    if [[ $arch == aarch64 ]]; then echo '    on_arm do'; else echo '    on_intel do'; fi
    cat <<RUBY
      url "https://github.com/HeyXinbo/Righty/releases/download/v$version/$name"
      sha256 "$sha"
    end
RUBY
  done
  echo '  end'
done
cat <<'RUBY'
  def install
    bin.install Dir["righty-*"].first => "righty"
  end

  def caveats
    "Run righty sync after installation or upgrade. Use brew upgrade righty for updates."
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/righty version")
  end
end
RUBY
