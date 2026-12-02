# Track & reduce CO₂ emissions from your local computing

AI can benefit society in many ways, but given the energy needed to support the computing behind AI, these benefits can come at a high environmental price. Use CodeCarbon to track and reduce your CO₂ output from code running on your own hardware. For tracking emissions from remote GenAI API calls (OpenAI, Anthropic, etc.), see [EcoLogits](https://ecologits.ai/latest/?utm_source=codecarbon&utm_medium=docs).

## What we are

- **A lightweight, easy to use Python library** – Simple API to track emissions
- **Open source, free & community driven** – Built by and for the community
- **Effective visual outputs** – Put emissions in context with real-world equivalents

## Quickstart

### Python

Install CodeCarbon:

``` bash
pip install codecarbon
```

Track your code with a context manager:

```python
from codecarbon import EmissionsTracker

tracker = EmissionsTracker()
tracker.start()

# Your code here

emissions = tracker.stop()
print(f"Emissions: {emissions} kg CO₂")
```

[**Learn more** →](tutorials/first-tracking.md)

### CLI

Track any command without changing your code:

``` bash
codecarbon monitor --no-api -- python train.py
```

Or detect your hardware:

``` bash
codecarbon detect
```

[**Learn more** →](tutorials/cli.md)

---

## Computer emits CO₂. We started measuring how much

A single datacenter can consume large amounts of energy to run computing code. An innovative new tracking tool is designed to measure the climate impact of artificial intelligence.

*Kana Lottick, Silvia Susai, Sorelle Friedler, and Jonathan Wilson.* [Energy Usage Reports: Environmental awareness as part of algorithmic accountability](http://arxiv.org/abs/1911.08354). *NeurIPS Workshop on Tackling Climate Change with Machine Learning, 2019.*

<div class="video-wrapper" markdown="1">>
<video width="640" height="360" controls >
    <source src="https://player.vimeo.com/external/482564729.hd.mp4?s=70d4f409870b0af74fa5e61d0d17bfe34a4d4282&profile_id=175" type="video/mp4">
  </video>
</div>

## Quick links

| Section | Description |
|---------|-------------|
| [Quickstart](tutorials/first-tracking.md) | Get started in 5 minutes |
| [Installation](how-to/installation.md) | Install CodeCarbon |
| [CLI Tutorial](tutorials/cli.md) | Track emissions from the command line |
| [Python API Tutorial](tutorials/python-api.md) | Track emissions in Python code |
| [Comparing Model Efficiency](tutorials/comparing-model-efficiency.md) | Measure carbon efficiency across ML models |
| [Accurate CPU measurements (Linux/RAPL)](how-to/enable-rapl.md) | Read real energy counters instead of estimating |
| [Troubleshooting](how-to/troubleshooting.md) | Fix warnings and numbers that look wrong |
| [API Reference](reference/api.md) | Full parameter documentation |
| [Framework Examples](how-to/scikit-learn.md) | Example usage patterns |
| [Methodology](explanation/methodology.md) | How emissions are calculated |
| [Accuracy and validation](explanation/accuracy.md) | How accurate the numbers are, and why |
| [Alternatives comparison](explanation/alternatives.md) | CodeCarbon vs other carbon tracking tools |
| [EcoLogits](https://ecologits.ai/latest/?utm_source=codecarbon&utm_medium=docs) | Track emissions from GenAI API calls |
| [Agentic Footprint](https://mlco2.github.io/agentic-footprint/) | Measure the energy use and carbon footprint of AI coding agents (beta) |
| [CodeCarbon desktop app](https://github.com/mlco2/codecarbon-gui) | Track your computer's energy use and CO₂ emissions, and see your history, from the tray (unsigned beta) |
| [Discord Community](https://discord.gg/GS9js2XkJR) | Chat with us and the community |

## Contributors & Acknowledgements

CodeCarbon is built by a community of open-source contributors and supported by organizations committed to sustainable computing.

- **[Contributors](https://github.com/mlco2/codecarbon/graphs/contributors)** - See everyone who has contributed to the project
- **[Citation](https://doi.org/10.5281/zenodo.4658424)** - Cite CodeCarbon in your research
- **[Partners](https://github.com/mlco2/codecarbon#partners)** - The organizations supporting this work
