# device-farm

A self-hosted test farm for Android and iOS UI tests, made of hardware you already have: Macs, small ARM boards, old phones
and a rooted Pixel.

| Folder | What it is | Status |
|---|---|---|
| [`pixel-avf/`](pixel-avf/README.md) | Run ReDroid Android containers in the Linux VM of a rooted Pixel phone, as a root service that keeps running with the screen off. Full step-by-step guide. | ready |
| [`android-pool/`](android-pool/README.md) | One queue of Android UI tests over emulators, ReDroid containers and real phones on several machines: coordinator and worker service, installers, a client for hooks and CI, an example config. | ready |
| [`ios-pool/`](ios-pool/README.md) | One queue of iOS UI tests over warm Simulator pools on several Macs, plus a real iPhone: coordinator and worker service, the scripts and hooks, installers, a client, example configs. | ready |
| [`shared/`](shared/README.md) | Code both pools use, such as the memory guard. | ready |
| [`tests/`](tests/README.md) | The tests of the shared and pool code, and of the name gate. | ready |

This is the companion to [our article about our test device farm](https://babyzzz.app/blog/device-farm). Reusing devices is a core philosophy for
us: before we buy hardware, we give what we already own another job.

## How the pools are configured

Each pool reads one config file. It holds the repository and deploy key, which files decide when a test result is still valid,
the build commands, the device labels and the listen address.

- Every setting can be overridden with a `DF_*` environment variable.
- The example config lives in each pool's folder as `pool.example.json`. Copy it and change the values.
- Your own values stay in your own repository. This repository holds no project names, hosts or addresses.

See [SECURITY.md](SECURITY.md) before you put a pool on a network, and [CONTRIBUTING.md](CONTRIBUTING.md) to send a change.

## License

ISC, see [LICENSE](LICENSE). ReDroid, Magisk, Debian and Android are their authors' projects under their own licenses.
