# device-farm

A self-hosted test farm for Android and iOS UI tests, made of hardware you already have: Macs, small ARM boards, old phones
and a rooted Pixel.

| Folder | What it is | Status |
|---|---|---|
| [`pixel-avf/`](pixel-avf/README.md) | Run ReDroid Android containers in the Linux VM of a rooted Pixel phone, as a root service that keeps running with the screen off. Full step-by-step guide. | ready |
| `android-pool/` | One queue of Android UI tests over emulators, ReDroid containers and real phones on several machines. | coming |
| `ios-pool/` | One queue of iOS UI tests over warm Simulator pools on several Macs, plus a real iPhone. | coming |
| `shared/` | Code both pools use, such as the memory guard. | coming |

This is the companion to [our article about our test device farm](https://babyzzz.app/blog/device-farm). Reusing devices is a core philosophy for
us: before we buy hardware, we give what we already own another job.

## License

ISC, see [LICENSE](LICENSE). ReDroid, Magisk, Debian and Android are their authors' projects under their own licenses.
