"""The consumer owns runtime selection and installation inputs."""

load("@bazel_tools//tools/build_defs/repo:http.bzl", "http_archive")
load("@curlewlabs_rules_bun//bun:repositories.bzl", "bun_install")

_BUN = {
    "mac os x/aarch64": ("darwin-aarch64", "b5d6bc2e13caf14e57c89661e89efd073ff16165b41bfe43882616410609cd10", "@nodejs_darwin_arm64//:bin/nodejs/bin/node"),
    "mac os x/x86_64": ("darwin-x64", "a4972e778cce4b6a194d7d289f326aa61576d71d80b7a53e9da2f3739566e5fd", "@nodejs_darwin_amd64//:bin/nodejs/bin/node"),
    "linux/aarch64": ("linux-aarch64", "18656a3bf0ea5641f5796ae4213b75255579a70a0fded2f337933785568cdf84", "@nodejs_linux_arm64//:bin/nodejs/bin/node"),
    # Baseline avoids requiring AVX2 merely to acquire packages on x86 hosts.
    "linux/amd64": ("linux-x64-baseline", "dcb23a18a1c2fff12d57bcef696dbbb42eb67fde29f43816ecb595459a24c463", "@nodejs_linux_amd64//:bin/nodejs/bin/node"),
}

def _deps(ctx):
    platform = ctx.os.name + "/" + ctx.os.arch
    if platform not in _BUN:
        fail("Unsupported consumer host: " + platform)
    archive, sha256, node = _BUN[platform]
    http_archive(
        name = "consumer_bun",
        # renovate: datasource=github-releases depName=oven-sh/bun extractVersion=^bun-v(?<version>.+)$
        urls = ["https://github.com/oven-sh/bun/releases/download/bun-v1.4.5/bun-" + archive + ".zip"],
        sha256 = sha256,
        strip_prefix = "bun-" + archive,
        build_file_content = 'exports_files(["bun"])',
    )
    bun_install(
        name = "npm",
        bun = "@consumer_bun//:bun",
        node = node,
        package_json = "//:package.json",
        lock = "//:bun.lock",
        inputs = {"//:lifecycle.cjs": "lifecycle.cjs"},
    )

deps = module_extension(implementation = _deps, os_dependent = True, arch_dependent = True)
