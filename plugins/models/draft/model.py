"""Draft decoder for speculative decoding: LLaMA-style (RMSNorm, RoPE, SwiGLU, QK-norm), tied embeddings,
the target's vocabulary, wrapped as a Hugging Face PreTrainedModel so generate(assistant_model=...) accepts it.

  python model.py                    print parameter counts for every preset
  python model.py --check-generate   CPU check that the smoke preset runs generate() with a KV cache

No padding support: packed training and batch-1 assisted generation only.
"""
import argparse

import torch
import torch.nn as nn
import torch.nn.functional as F
from transformers import GenerationMixin, PretrainedConfig, PreTrainedModel
from transformers.cache_utils import DynamicCache
from transformers.modeling_layers import GradientCheckpointingLayer
from transformers.modeling_outputs import BaseModelOutputWithPast, CausalLMOutputWithPast

# -- Qwen2.5 config vocab (padded past the tokenizer's 151665); assisted generation checks equality
QWEN_VOCAB = 151936

# -- batch-1 decode is per-layer overhead bound, so draft cost tracks depth: full is shallow and wide,
#    deep is the same budget at 12 layers for comparison
PRESETS = {
    "full": dict(hidden_size=1024, num_hidden_layers=6, num_attention_heads=16, intermediate_size=2816),
    "deep": dict(hidden_size=768, num_hidden_layers=12, num_attention_heads=12, intermediate_size=2048),
    "smoke": dict(hidden_size=128, num_hidden_layers=2, num_attention_heads=4, intermediate_size=384),
}


class DraftConfig(PretrainedConfig):
    model_type = "emeril_draft"

    def __init__(self, vocab_size=QWEN_VOCAB, hidden_size=768, num_hidden_layers=12, num_attention_heads=12,
                 intermediate_size=2048, rope_theta=10000.0, rms_norm_eps=1e-6, initializer_range=0.02,
                 tie_word_embeddings=True, **kwargs):
        self.vocab_size = vocab_size
        self.hidden_size = hidden_size
        self.num_hidden_layers = num_hidden_layers
        self.num_attention_heads = num_attention_heads
        self.num_key_value_heads = num_attention_heads
        self.head_dim = hidden_size // num_attention_heads
        self.intermediate_size = intermediate_size
        self.rope_theta = rope_theta
        self.rms_norm_eps = rms_norm_eps
        self.initializer_range = initializer_range
        super().__init__(tie_word_embeddings=tie_word_embeddings, **kwargs)


class RMSNorm(nn.Module):
    def __init__(self, dim, eps):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.eps = eps

    def forward(self, x):
        h = x.float()
        h = h * torch.rsqrt(h.pow(2).mean(-1, keepdim=True) + self.eps)
        return h.to(x.dtype) * self.weight


def rope(positions, head_dim, theta, dtype):
    # -- positions (T,) -> cos, sin (T, head_dim)
    inv = 1.0 / (theta ** (torch.arange(0, head_dim, 2, device=positions.device).float() / head_dim))
    freqs = torch.outer(positions.float(), inv)
    emb = torch.cat((freqs, freqs), dim=-1)
    return emb.cos().to(dtype), emb.sin().to(dtype)


def rotate(x, cos, sin):
    x1, x2 = x.chunk(2, dim=-1)
    return x * cos + torch.cat((-x2, x1), dim=-1) * sin


class Attention(nn.Module):
    def __init__(self, cfg, layer_idx):
        super().__init__()
        self.layer_idx = layer_idx
        self.n_head, self.head_dim = cfg.num_attention_heads, cfg.head_dim
        self.qkv = nn.Linear(cfg.hidden_size, 3 * cfg.hidden_size, bias=False)
        self.o_proj = nn.Linear(cfg.hidden_size, cfg.hidden_size, bias=False)
        self.q_norm = RMSNorm(cfg.head_dim, cfg.rms_norm_eps)
        self.k_norm = RMSNorm(cfg.head_dim, cfg.rms_norm_eps)

    def forward(self, x, cos, sin, cache):
        B, T, C = x.shape
        q, k, v = self.qkv(x).view(B, T, 3, self.n_head, self.head_dim).permute(2, 0, 3, 1, 4)
        q = rotate(self.q_norm(q), cos, sin)
        k = rotate(self.k_norm(k), cos, sin)
        past = 0
        if cache is not None:
            past = cache.get_seq_length(self.layer_idx)
            k, v = cache.update(k, v, self.layer_idx)
        if past == 0:
            y = F.scaled_dot_product_attention(q, k, v, is_causal=T > 1)
        elif T == 1:
            y = F.scaled_dot_product_attention(q, k, v)
        else:
            # -- several new tokens on a cache: query i sees keys up to past + i
            mask = torch.ones(T, past + T, dtype=torch.bool, device=x.device).tril(past)
            y = F.scaled_dot_product_attention(q, k, v, attn_mask=mask)
        return self.o_proj(y.transpose(1, 2).reshape(B, T, C))


class SwiGLU(nn.Module):
    def __init__(self, cfg):
        super().__init__()
        self.gate = nn.Linear(cfg.hidden_size, cfg.intermediate_size, bias=False)
        self.up = nn.Linear(cfg.hidden_size, cfg.intermediate_size, bias=False)
        self.down = nn.Linear(cfg.intermediate_size, cfg.hidden_size, bias=False)

    def forward(self, x):
        return self.down(F.silu(self.gate(x)) * self.up(x))


class Block(GradientCheckpointingLayer):
    def __init__(self, cfg, layer_idx):
        super().__init__()
        self.norm1 = RMSNorm(cfg.hidden_size, cfg.rms_norm_eps)
        self.attn = Attention(cfg, layer_idx)
        self.norm2 = RMSNorm(cfg.hidden_size, cfg.rms_norm_eps)
        self.mlp = SwiGLU(cfg)

    def forward(self, x, cos, sin, cache=None):
        x = x + self.attn(self.norm1(x), cos, sin, cache)
        return x + self.mlp(self.norm2(x))


class DraftPreTrainedModel(PreTrainedModel):
    config_class = DraftConfig
    base_model_prefix = "model"
    supports_gradient_checkpointing = True
    _no_split_modules = ["Block"]
    _supports_sdpa = True


class DraftModel(DraftPreTrainedModel):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.embed_tokens = nn.Embedding(cfg.vocab_size, cfg.hidden_size)
        self.layers = nn.ModuleList(Block(cfg, i) for i in range(cfg.num_hidden_layers))
        self.norm = RMSNorm(cfg.hidden_size, cfg.rms_norm_eps)
        self.post_init()

    def get_input_embeddings(self):
        return self.embed_tokens

    def set_input_embeddings(self, value):
        self.embed_tokens = value

    def forward(self, input_ids, past_key_values=None, use_cache=False, **kwargs):
        if use_cache and past_key_values is None:
            past_key_values = DynamicCache(config=self.config)
        past = past_key_values.get_seq_length() if past_key_values is not None else 0
        x = self.embed_tokens(input_ids)
        pos = torch.arange(past, past + input_ids.shape[1], device=input_ids.device)
        cos, sin = rope(pos, self.config.head_dim, self.config.rope_theta, x.dtype)
        for layer in self.layers:
            x = layer(x, cos, sin, past_key_values)
        return BaseModelOutputWithPast(last_hidden_state=self.norm(x), past_key_values=past_key_values)


class DraftForCausalLM(DraftPreTrainedModel, GenerationMixin):
    _tied_weights_keys = {"lm_head.weight": "model.embed_tokens.weight"}

    def __init__(self, cfg):
        super().__init__(cfg)
        self.model = DraftModel(cfg)
        self.lm_head = nn.Linear(cfg.hidden_size, cfg.vocab_size, bias=False)
        self.post_init()

    def get_output_embeddings(self):
        return self.lm_head

    def set_output_embeddings(self, value):
        self.lm_head = value

    def forward(self, input_ids, past_key_values=None, use_cache=False, logits_to_keep=0, **kwargs):
        out = self.model(input_ids, past_key_values=past_key_values, use_cache=use_cache)
        h = out.last_hidden_state[:, -logits_to_keep:] if logits_to_keep else out.last_hidden_state
        return CausalLMOutputWithPast(logits=self.lm_head(h), past_key_values=out.past_key_values)


def build(preset, vocab_size=QWEN_VOCAB):
    return DraftForCausalLM(DraftConfig(vocab_size=vocab_size, **PRESETS[preset]))


def count(model):
    # -- tied weights counted once; parameters() deduplicates shared tensors
    total = sum(p.numel() for p in model.parameters())
    emb = model.model.embed_tokens.weight.numel()
    return total, emb


def check_generate():
    torch.manual_seed(0)
    m = build("smoke").eval()
    assert m.lm_head.weight.data_ptr() == m.model.embed_tokens.weight.data_ptr()
    ids = torch.randint(0, 1000, (1, 12))
    cached = m.generate(ids, max_new_tokens=8, do_sample=False, use_cache=True)
    plain = ids
    for _ in range(8):
        nxt = m(plain).logits[:, -1].argmax(-1, keepdim=True)
        plain = torch.cat([plain, nxt], dim=1)
    # -- multi-token append on a warm cache, the path assisted generation uses after a rejection
    cache = DynamicCache(config=m.config)
    m(plain[:, :10], past_key_values=cache, use_cache=True)
    tail = m(plain[:, 10:14], past_key_values=cache, use_cache=True).logits
    full = m(plain[:, :14]).logits[:, 10:14]
    print("cached generate == uncached greedy:", torch.equal(cached, plain))
    print("multi-token cache append max abs diff:", (tail - full).abs().max().item())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-generate", action="store_true")
    args = ap.parse_args()
    for name in PRESETS:
        total, emb = count(build(name))
        print(f"{name:6s} params {total / 1e6:7.1f}M  embedding {emb / 1e6:6.1f}M ({100 * emb / total:4.1f}%)  "
              f"non-embedding {(total - emb) / 1e6:6.1f}M")
    if args.check_generate:
        check_generate()
