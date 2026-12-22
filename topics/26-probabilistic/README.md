# Topic 26 — Indexing & Probabilistic Data Structures

**Why this matters:** indexes are bets — write amplification paid for read
speed. Probabilistic structures make a sharper bet: be *slightly wrong* in
a bounded, one-sided way and win in space and time: about one order of
magnitude for a blocked bloom filter against a hash set or a binary search, and
four orders of magnitude of space for HyperLogLog (16 KB against a 224 MB set). Redis
PFCOUNT, RocksDB's bloom-per-SST, roaring in Lucene/ClickHouse — this is
production math, not exotica.

## Our motivation numbers first (Apple M3 Pro, 10M sorted u64, 2026-10-27, idle machine)

The nanoseconds are the median of three idle-machine runs (the `notes.md`
baseline) and move by a few percent between idle runs; the ratios, which are
what the topic is about, hold in every run. `./verify.sh 26` gives your
machine's.

| point-miss lookup | ns | memory |
|---|---|---|
| binary search over sorted vec | 151 | 76 MB (the data) |
| BTreeMap | 218 | ~200 MB |
| HashSet | 14 | **224 MB** |
| blocked bloom (stub target) | ~10-15 | **12 MB** at 10 bits/key |

The reference solution (`notes.md`, "Reference numbers") measured the stub
target: blocked bloom at 10 bits/key answered a miss in 12 ns with a 0.96%
false-positive rate in 11.9 MiB — against 224 MB for the HashSet (19x smaller)
and 76 MB for the sorted keys (6.4x smaller) — and HyperLogLog counted the 10 M
keys to 1.33% error in 16 KB, 14,000x smaller than the HashSet. Those are the
"orders of magnitude": one in time, one to four in space, depending on whether
you need membership or only a count.

The whole topic in one row: the bloom filter should answer "definitely
absent" at HashSet speed with 5% of HashSet's memory — by being wrong
(one-sided!) 1% of the time. And binary search's 151 ns is ~23 dependent
probes (6.5 ns each on average, the top levels being cached); the
learned index bets most of that tree walk is predictable.

## The three families

```
  FILTERS: "is X in the set?"          one-sided error (no false negatives)
    bloom ── blocked bloom ── cuckoo ── xor ── ribbon
    (k probes) (1 cache line) (+delete) (static,   (rocksdb's pick:
                                        1.23x info  space near xor,
                                        bound)      streaming build)

  SKETCHES: "how many / how often?"    bounded relative error
    HLL (count distinct)  count-min (frequencies)  t-digest (quantiles)

  LEARNED / SUCCINCT: "where is X?"    bounded position error
    RMI ── PGM (eps-guarantee PLA) ── ALEX (updatable gapped arrays)
    Elias-Fano (postings/adjacency in near-information-theoretic space)
```

## Bloom math you should be able to reproduce

```
  k probes, b bits/key:  FPR ≈ (1 − e^(−k/b))^k
  optimal k = b·ln2  →  at 10 bits/key: k≈7, FPR ≈ 0.82%
  rule of thumb: +1.44 bits/key HALVES the FPR; +4.79 bits/key cuts it 10x
  (log10(1/FPR) = b·ln2²/ln10 = 0.209·b, so one bit/key is ~1.6x)
  spot-check: 10 bits/key ≈ 0.82%, 16 ≈ 0.046%
```

Blocked bloom (RocksDB `FastLocalBloomImpl`, util/bloom_impl.h:144) puts
all k probes in ONE 512-bit cache line: a miss costs exactly one memory
access instead of k. The price is Poisson crowding — some lines hold too
many keys and their FPR spikes (bloom_impl.h:42 `CacheLocalFpRate` sums
the two tails). Measured claim to verify in the stub: ~1.5-2× the standard
FPR at the same bits/key, for k× fewer misses.

## The lineage in one diagram

```mermaid
flowchart LR
    B["bloom '70<br/>k probes, k misses"] --> BB["blocked bloom<br/>1 line, FPR tax"]
    B --> C["cuckoo CoNEXT'14<br/>fingerprints in buckets:<br/>DELETE + better FPR<br/>at high bpk"]
    C --> X["xor JEA'20<br/>static, 1.23 bits/fp-bit,<br/>build-once peel-graph"]
    X --> R["ribbon arXiv'21<br/>same space family,<br/>banded linear algebra,<br/>rocksdb bloom_v2 successor"]
```

Cuckoo's enabling trick (RedisBloom cuckoo.c:122 `getAltHash`): the
alternate bucket is `i XOR hash(fp)` — computable from the *fingerprint
alone*, so residents can be kicked without knowing their original keys.
Deletion falls out: fingerprints are discrete residents, not smeared bits.

## HLL: counting distinct in 12 KB

One hashed key contributes only its leading-zero count. Register j keeps
the max rank seen among keys landing there; harmonic-mean magic turns
16,384 six-bit maxima into a cardinality estimate at 0.81% standard error
(P=14). Redis (`hyperloglog.c`) adds a sparse encoding — ZERO/XZERO/VAL
opcodes (:380) — so an HLL tracking 100 elements costs ~30 bytes, not
12 KB, and promotes to dense at 3 KB (:593 `hllSparseToDense`). Merge =
register-wise max = perfect sharding (PFMERGE; AVX2 version at :1116).

## Learned indexes: the index IS a model

PGM (pgm_index.hpp:67): recursively fit piecewise-linear segments with a
HARD error bound ε — lookup = walk 2-3 segment levels, binary-search a
2ε+2 window. On smooth key distributions, segments ≪ n and the hot path
fits in cache where a B-tree's top levels don't even. ALEX answers the
update question with gapped arrays + model-based insertion (alex_nodes.h;
exponential search from the predicted slot). The honest question our bench
asks: does PGM's 151→~100 ns win survive keys that aren't uniform, and
does ALEX survive adversarial inserts? (Predict in notes.md first.)

**Newer work: the model as a hint, not the index.** *Replace or Augment:
Rethinking the Role of Learned Indexes in Relational Databases* (Chen et al.,
PVLDB 20(1), [PDF](https://www.vldb.org/pvldb/vol20/p1-chen.pdf)) keeps
InnoDB's B-tree and adds a small in-memory model that maps a key straight to a
leaf; if the model is stale, the search walks right from there. The model is
at best 0.51% of the size of the 20.44 GB tree (§5.3.4), and throughput is up
to 7.45× the plain B-tree and 5.60× InnoDB's adaptive hash index (§5.3.1, Fig.
9; MySQL 8.0.41). Look at where that comes from: skipping the descent cuts
single-threaded traversal latency by 34.8% and 64-threaded latency by 90.1%
(§5.6.1, Fig. 16), so most of the gain is *latches not taken*, and the paper
has no B-tree with optimistic latches to compare against ([topic
9](../09-concurrency/README.md)).

## Geo indexes: 2D keys through 1D indexes

Same theme as learned indexes — encode structure into the key. Redis/
valkey GEO is not a spatial index at all: it's a **52-bit interleaved
geohash stored as a zset score**. Bit-interleave lat/lon
(`interleave64`, geohash.c:52 — the Morton/Z-order trick with magic
masks), and prefix-similar codes = spatially-near points, so a bounding
box becomes a handful of zset RANGE queries
(`scoresOfGeoHashBox`, geo.c:337: score range = hashcode << shift to
hashcode+1 << shift). GEOSEARCH = pick a cell size covering the radius
(`geohashEstimateStepsByRadius`, geohash_helper.c:64), scan the cell +
its 8 neighbors (`membersOfAllNeighbors`, geo.c:374), then exact
haversine post-filter — a candidate-generation + verification pattern,
exactly like a bloom filter's "maybe" answer.

```
 the menu:
 Z-order/geohash   interleave bits; 1D-index reuse   discontinuities at
                   (zset, B-tree, anything)          cell boundaries
 Hilbert curve     better locality (no big jumps)    costlier encode
 R-tree            bounding-box tree (Guttman'84);   overlap ⇒ multi-path
                   PostGIS via GiST                  descent; R* splits
 S2 / H3           sphere-native cells (Google/Uber) discrete cells only,
                   hierarchy = prefix                great for sharding
```

The deep lesson: postgres didn't hardcode any of these — GiST is an
*extensible* index AM (topic 26's indexam guide) where R-tree is just
one `picksplit`/`penalty` implementation. Geohash-in-a-zset is the
opposite move: zero new index structures, reuse what you have.
→ guide: [`reading-geo-indexes.md`](reading-geo-indexes.md)

## The stubs (experiments/)

| stub | contract |
|---|---|
| `bloom::BlockedBloom` | zero false negatives; FPR < 2.5% at 10 bpk (< 4× theory); halves 8→16 bpk; whole-cache-line sizing |
| `cuckoo::CuckooFilter` | no FN at 90% load; FPR < 1% (12-bit fp); delete works AND leaves others intact; graceful full-failure |
| `hll::Hll` | < 3% error at 1K/100K/5M; merge registers == union registers exactly |
| `pgm::LearnedIndex` | ε-window always contains the key; uniform 1M keys → < 2K segments; ε holds on hostile distributions |

Roaring already has a stub in topic 23 (`postings.rs` — array/bitmap
containers); this topic's reading guide adds run containers + galloping +
SIMD over roaring-rs.

## Reading guides

- [reading-bloom-to-ribbon.md](reading-bloom-to-ribbon.md) — Bloom → blocked → ribbon: fifty years of filter fixes
- [reading-cuckoo-xor.md](reading-cuckoo-xor.md) — Cuckoo & XOR filters: fingerprints you can delete
- [reading-hyperloglog.md](reading-hyperloglog.md) — HyperLogLog: count distinct in 12 KB
- [reading-learned-indexes.md](reading-learned-indexes.md) — Learned indexes: the index is a model of the CDF
- [reading-roaring-internals.md](reading-roaring-internals.md) — Roaring bitmaps: adaptive containers for integer sets
- [reading-geo-indexes.md](reading-geo-indexes.md) — Geo indexes: 2D queries through the 1D index you already have
- [reading-postgres-indexam.md](reading-postgres-indexam.md) — Postgres index AMs: nbtree, GIN, BRIN — the exact baseline

## Cross-topic links

- Topic 4 (LSM): blooms exist because LSM point-misses touch every level.
- Topic 12: BRIN ≈ zone maps; topic 23: roaring = the postings kernel,
  {last_doc, max_score} skip data = a filter on score.
- Topic 20: roaring's array↔bitmap switch = GraphBLAS sparse↔bitmap at
  64K granularity (the same density crossover, measured twice).
- Topic 9 (HLL for count-distinct) → M26's approximate `count(DISTINCT)`.
