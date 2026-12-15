# llmt

`llmt` is a configurable toolkit for running and improving local language models on a single GPU.

- **One OpenAI-compatible gateway, multiple backends.** Switch workloads through a single endpoint across `llama.cpp`, Strata, SGLang, and remote SSH-hosted backends. Configure a concise model menu and backend profiles in TOML.
- **Active-workload GPU Guard.** `guard.py` watches configured GPU workloads and video editors, then yields VRAM by pausing or unloading managed model processes according to policy.
- **A local LoRA SFT workflow.** Manage a training queue, adapter registry, and blind A/B evaluation flow from one configuration root.

## Quick start

Install the package and copy `llmt.example.toml` to `llmt.toml`. Set `root`, executable paths, model profiles, and the GPU guard policy for your machine.

```console
python -m pip install -e .
llmt --config llmt.toml gateway serve
```

The gateway listens on loopback by default. Add network listeners only when you have configured authentication and an appropriate firewall policy. The example configuration uses placeholder paths and disabled guard automation; review every setting before enabling it.

## Configuration

`llmt.example.toml` documents generic model menu entries, `llama.cpp` / Strata / SGLang backend profiles, remote SSH forwarding, and GPU guard thresholds. Relative paths resolve from the configured `root`.

## Development

Run the portable unit suite offline:

```console
python -m pytest tests
```

The core library uses the Python standard library. Training engines may require additional machine-specific ML dependencies and model files.

## License

MIT
