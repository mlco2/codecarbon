# When to use CodeCarbon

CodeCarbon tracks carbon emissions from **local computing**—code that runs on hardware you control.

## Use CodeCarbon when you

- **Train models** on your machine, server, or cloud VM
- **Run inference** on your own hardware (laptop, GPU server, on-prem)
- **Execute any code** that consumes electricity on infrastructure you control

CodeCarbon measures actual power consumption (CPU, GPU, RAM) and converts it to CO₂ emissions using grid carbon intensity.

## Use EcoLogits when you

- **Call GenAI APIs** (OpenAI, Anthropic, Mistral, Hugging Face, etc.)
- **Don't control the hardware**—the model runs on the provider's infrastructure
- **Want to estimate** the environmental impact of API requests from request metadata

[EcoLogits](<https://ecologits.ai/latest/?utm_source=codecarbon&amp;utm_medium=docs>) estimates impacts from API calls without access to the underlying hardware.

## Both are complementary

Use CodeCarbon for training and local inference. Use EcoLogits for remote API inference. Together they cover the full lifecycle of AI workloads.

## Related CodeCarbon projects

Which one to use:

- Measuring your own Python code, such as training or local inference: the CodeCarbon package.
- Measuring AI coding agents such as Claude Code or Codex: Agentic Footprint.
- Measuring your whole computer without writing code: the CodeCarbon desktop app.
- [Agentic Footprint](<https://mlco2.github.io/agentic-footprint/>) (`afoot`) is an open-source command-line tool that measures the energy use and carbon footprint of four AI coding agents: Claude Code, Codex, OpenCode and Pi. It uses CodeCarbon for local energy and EcoLogits to estimate remote inference. It is a public beta; its [source code](<https://github.com/mlco2/agentic-footprint>) is on GitHub.
- The [CodeCarbon desktop app](<https://github.com/mlco2/codecarbon-gui>) is a tray and menu-bar app that tracks your computer's energy use and CO₂ emissions. From the tray or menu bar you can start and stop a measurement, watch live power, energy and CO₂e, and browse your history. Its Agents tab uses `afoot`. You don't need Python, and there are installers for macOS, Windows and Linux. It is an unsigned public beta.

## Other tools

For a comparison with carbontracker, eco2AI, experiment-impact-tracker, Zeus, Scaphandre, ML CO2 Impact and cloud provider tooling, see [CodeCarbon and the alternatives](<https://docs.codecarbon.io/latest/explanation/alternatives/index.md>).
