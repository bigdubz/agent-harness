| | **Executor + script** | **External cheat** | **DMA / hardware** |
|---|---|---|---|
| Where code runs | *Inside* `RobloxPlayerBeta.exe` | Separate process, reads memory | Second PC via a PCIe FPGA card |
| Language | Luau (script) + C++ (injector) | C++ / C# | C++ firmware + second-PC software |
| What it can do | Anything the client can be made to do | Read world state, draw overlay, move mouse | Same, but invisible to usermode telemetry |
| Breaks on | Every client patch (offsets/hook targets) | Every patch where the offset dump moves | Same, less often |
| Detectability | Highest (code in protected address space) | Low (read-only, no injection) | Lowest |
| Cost today | Mostly free, key-gated or ad-funded | ~$8–$30 lifetime | Card + software |
