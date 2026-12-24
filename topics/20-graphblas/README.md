# Topic 20 — Sparse Linear Algebra & GraphBLAS Internals

Deep home turf. FalkorDB calls the GraphBLAS API daily; this topic
owns what's *underneath*: the formats SuiteSparse switches between,
the four SpGEMM engines behind one `GrB_mxm`, masks as the
execution model, and why push-vs-pull BFS is just SpMSpV-vs-SpMV.
M20 is the capstone's heart: our own kernels + delta matrices
replace the M13 adjacency core.

## 1. The format lattice (what one GrB_Matrix really is)

```
 density →
 hypersparse ──► sparse (CSR/CSC) ──► bitmap ──► full
 (rows list     (rowptr[n+1] +        (byte per  (no structure,
  only nonempty  colidx per edge)      cell +     just values)
  rows: h[] +                          values)
  their ptrs)

 nvals ≪ nrows   nvals ~ O(nrows)     nvals >    every cell
 (10M×10M with   the graph default    40% of     present
  100K edges)                         n×m (dims
                                      > 64)
```

Switch heuristics are *numbers in the code*, not magic:
sparse→bitmap when `nnz > bitmap_switch * nrows*ncols`
(GB_convert_sparse_to_bitmap_test.c:32-38), where `bitmap_switch` is
indexed by `min(vlen, vdim)`, **not by the operator** — 0.04 at
dimension 1 rising to **0.40 above 64** (GB_Global.c:183-191, selected
by GB_Global.c:499-510), so every graph-sized matrix reads the same
0.40; hyper↔sparse via `hyper_switch` on the count of non-empty vectors
(GB_conform_hyper.c:52); all applied by `GB_conform`
(GB_conform.c:150, cases at :157-160, :166-169, :175-184, :190-193)
after every operation. Why hypersparse matters
to FalkorDB: node IDs are a namespace, most rows of a relation
matrix are empty — CSR's rowptr alone for 10M nodes = 80 MB *per
relation type* without it.

**Newer work: choose the format per block, not per matrix.** SuiteSparse picks
one format for a whole matrix. *AdaBool: Sparse Boolean Matrix Processing with
Adaptive Data Representation* (Yang et al., SIGMOD 2027,
[arXiv:2610.21264](https://arxiv.org/abs/2610.21264)) splits each row into
256-column blocks and stores a block as byte offsets, or as a bitmap once it
holds more than 33 entries. On its production workload the average latency is
0.158 ms, 7.4× faster than cuSPARSE (§6.3, Table 1; RTX 4090 D); memory is
0.51× cuBool's on the same dataset (§6.5, Table 5). The abstract's "over an
order of magnitude" comes from microbenchmarks, not from that workload. It
matters here because a relationship matrix is Boolean, but the limits are
strict: GPU only, and the left operand is static and pre-encoded, so nothing
in the paper says how such blocks would take single-edge writes the way a
delta matrix does.

## 2. One mxm, four engines (Source/mxm/)

```mermaid
flowchart TD
    MXM[GrB_mxm C&lt;M&gt;=A*B] --> META[GB_AxB_meta.c — pick engine]
    META -->|"mask present, C sparse: C&lt;M&gt;=A'*B"| DOT3["dot3 (pull):
one dot product PER ENTRY OF M
work ∝ nnz(M) — the mask PRUNES"]
    META -->|no mask, general| SAXPY3["saxpy3 (push/Gustavson):
C(:,j) += A(:,k)*B(k,j)
work ∝ flops — mask only FILTERS"]
    META -->|C bitmap/full| SAXBIT[saxbit / dot2 / dot4 variants]
```

`GB_AxB_saxpy3.c:22-60` is the scheduling essay: B split into
coarse tasks (own whole vectors) and fine tasks (teams share one
vector); each task independently picks **Gustavson** (dense
workspace of size m — the SPA) or **hash** (table sized 2×next-pow2
of estimated flops) — hash wins when the workspace would be cold.
The comment at GB_AxB_saxpy3.c:57-58 says "m/16"; the shipped
rule (`GB_hash_table_nitems`) is Gustavson when `flmax >= cvlen/2`
(GB_AxB_saxpy3_slice_balanced.c:65) or `hash_nitems >= cvlen/12` (:94),
and since `hash_nitems ≥ 2·flmax` always, no resize path exists. A
*flopcount* pass
(GB_AxB_saxpy3_flopcount.c) sizes everything first — cudf's
size/retrieve two-phase (topic 18), five years earlier.

`GB_AxB_dot3.c` computes `C<M>=A'*B` *only where M has entries* — the
reason FalkorDB masks are free performance, and the exact semantics
our stub reproduces.

## 3. Push vs pull = vxm vs mxv (the Beamer SC'12 story)

LAGraph's production BFS (template/LG_BreadthFirstSearch_SSGrB
_template.c) is direction-optimizing BFS written in linear algebra:

```
 push (frontier small):  q'<!visited> = q' * A     (GrB_vxm :307)
   work ∝ edges OUT of frontier — SpMSpV, saxpy engine
 pull (frontier huge):   q<!visited>  = AT * q     (GrB_mxv :313)
   work ∝ rows still unvisited × early-exit — SpMV dot engine,
   each unvisited vertex scans ITS in-edges, stops at first hit

 the whole heuristic is off while edges_unexplored < n  (:248-251)
 switch push→pull: pushwork > unexplored/α         α=8    (:253-262)
 switch pull→push: frontier shrinking below n/β2,  β2=512 (:263-278)
   — the two tests sit in mutually exclusive branches, not an OR,
   and LAGraph's α=8, β1=8, β2=512 are not Beamer's α=14, β=24
   (SC'12 §VI-B)
```

The semiring is `ANY_SECONDI` (:140-143): ANY = "any parent will do"
(Gunrock's benign-race, done algebraically — topic 18), SECONDI =
"the value is the edge's source index" — the parent vector computed
with zero comparisons. Guide: [reading-lagraph.md](reading-lagraph.md)
+ [reading-beamer-sc12.md](reading-beamer-sc12.md).

## 4. Masks, semirings, ANY — the execution model

The GraphBLAS trinity, as an *executor* design:

- **semiring (⊕,⊗)**: the inner loop's two ops. Swapping (+,×) for
  (min,+) turns SpMV into SSSP relaxation; (ANY,PAIR) turns it into
  reachability with early exit.
- **mask `C<M>=...`**: not post-filtering — dot3 *iterates the mask*,
  so structural masks change complexity class (triangle counting:
  compute (L*U')∘L touches only wedges that close — LAGr_
  TriangleCount.c:31-46 lists all six masked formulations).
- **accum + non-blocking mode**: GrB_wait boundaries let SuiteSparse
  defer/fuse — the API-level hook FalkorDB's delta matrices exploit.

## 5. Delta matrices — FalkorDB's own layer (fresh eyes)

[`~/repos/FalkorDB/src/graph/delta_matrix/`](https://github.com/FalkorDB/FalkorDB) — the answer to "GrB
matrices are fast to read, slow to mutate one edge at a time":

(That path is the C engine quoted here — FalkorDB 4.x, the `master`
branch, read at `ccb449a9a`; FalkorDB 6's Rust engine lives on `main`,
which has no `src/graph/`. Open the files with
`python3 tools/pinned-source.py show FalkorDB src/graph/delta_matrix/<file>`.)

```
 Delta_Matrix = M (settled GrB_Matrix, hypersparse CSR)
              + delta-plus  DP (pending additions)
              + delta-minus DM (pending deletions)
              + the same trio TRANSPOSED        (delta_matrix.h:108-115,
                                                state table :26-106)

 read:   A ≡ (M + DP) minus DM, probed DP → DM → M
         (delta_isStored.c:26/32/39 — legal because DP ∩ DM = ∅)
 write:  O(1)-ish into DP/DM (bitmap/hash-friendly, tiny)
 sync:   Delta_Matrix_wait — M ←(M ∪ DP) \ DM, clear deltas
         (delta_wait.c:36-57: deletions via GrB_transpose-as-copy
          with GrB_DESC_RSCT0 mask trick, additions via assign;
          thresholds at :89 and :97)
 mxm:    (A*M)<!A*DM> + A*DP — delta_mxm.c:104 masks only the
         settled multiply; the eWiseAdd of A*DP at :107 is unmasked
```

This is topic 3's LSM memtable+tombstones, rebuilt over matrices —
same read-merge, same deferred compaction, same "don't block the
writer" motive. Guide:
[reading-falkordb-delta-matrix.md](reading-falkordb-delta-matrix.md). The measured side of this design — flush cost, c + F/T, delta growth, and the same graph in a real FalkorDB — is [topic 51](../51-dynamic-graph-storage/README.md). [Topic 52](../52-graph-compression/reading-graphblas-bytes.md) counts the bytes per edge of these matrices (4.5 for an iso boolean, 12.5 for the UINT64 tensor, 32-bit indices) with a probe linked against FalkorDB's libgraphblas; renumbering is a row/column permutation that changes no result. [Topic 55](../55-datalog-engines/README.md) shows that the transitive-closure loop `D' = (D·A)⟨¬T⟩` is LAGraph's BFS level with a matrix frontier: its flops equal semi-naive evaluation's derivations, so GraphBLAS changes the cost of a derivation, not their number.

## 6. Parallelism: OpenMP inside SuiteSparse, rayon in Rust

SuiteSparse parallelizes with OpenMP, and the *scheduling decisions
are explicit code*, not `#pragma omp parallel for` sprinkled around:

```
 saxpy3 (GB_AxB_saxpy3.c:22-48):
   B's vectors ──► coarse tasks   (one thread OWNS whole columns)
              └──► fine tasks     (a TEAM shares one fat column,
                                   atomics on the workspace)
   how many threads? not "all of them":
   flopcount pre-pass  ──►  nthreads = GB_nthreads(total_flops,
                                         chunk, nthreads_max)
                            (GB_AxB_saxpy3_slice_balanced.c:424)
   tiny multiply ⇒ 1 thread — the parallelism is COSTED like a
   query plan, using the same flopcount that sizes hash tables
```

Even the flopcount pass itself is parallel
(`#pragma omp parallel for schedule(dynamic,1)` —
GB_AxB_saxpy3_flopcount.c:222). The philosophy: **static
work-partitioning from a cost estimate**, balanced up front
(`target_work_per_task`, slice_balanced.c:462), because the cost model
is cheap and accurate (flops are countable for SpGEMM).

The Rust translation is rayon, and it inverts the philosophy:

| | OpenMP (SuiteSparse) | rayon |
|---|---|---|
| unit | task list built up front | `join(a, b)` recursive split |
| balance | pre-computed from flopcount | work-stealing (crossbeam_deque) |
| thread count | costed per-operation | pool-global, steal if idle |
| skew handling | fine tasks + atomics | idle threads steal halves |
| code | ~500 lines of slicing | `par_iter().map(...)` |

rayon's `join` (rayon-core/src/join/mod.rs:93) pushes the second
closure onto the calling thread's deque and runs the first inline;
an idle thread steals the pushed half (registry.rs:248 — a
`crossbeam_deque::Stealer` per worker). Work-stealing makes the
flopcount pre-pass *optional*: skewed rows (RMAT's heavy tail) get
split and stolen dynamically. The price: stealing has per-task
overhead, so you still chunk (`with_min_len`) — a cost decision
OpenMP-SuiteSparse made statically.

No native-Rust GraphBLAS exists: `rustgraphblas` and
`graphblas_sparse_linear_algebra` are FFI bindings over SuiteSparse
(you inherit its OpenMP). A pure-Rust kernel core — M20 — parallelizes
with rayon and must answer saxpy3's questions itself: when is one
thread right, and who owns the workspace?
→ guide: [`reading-openmp-vs-rayon.md`](reading-openmp-vs-rayon.md)

**Newer work: equal flops can still run slower with more threads.** *Taming
Multi-Dimensional Skew in Sparse Matrix Multiplication with Contention-Aware
Scheduling* (Huang et al., PVLDB 20(3),
[arXiv:2610.36822](https://arxiv.org/abs/2610.36822)) shows a partition with a
high compression factor (flops per output nonzero) taking 2.76 s on one thread
and 8.93 s under default multithreaded partitioning (§2.2, Fig. 5; G500 scale
19), because threads doing the same kind of work fight over the shared cache.
Its scheduler mixes high- and low-compression morsels and picks hash or sort
for each. The honest gain is a geometric mean of **1.16×** over the hash
baseline on 20 SuiteSparse matrices (§4.2; 32 cores); the headline 81.01% is a
maximum. So balancing flops, by saxpy3's pre-pass or by stealing, handles load
skew and says nothing about contention. The paper measures neither
SuiteSparse:GraphBLAS nor rayon.

## 7. Where the other topics plug in

- SpGEMM hash-vs-Gustavson = topic 8's hash-vs-sort aggregation
  choice, per task.
- dot3's mask-driven iteration = topic 10's semi-join pushdown.
- saxpy3 flopcount pre-pass = topic 18's cudf size/retrieve.
- JIT'd semiring kernels = topic 19's jitifyer ladder — every
  measured number here runs through it.
- GPU GraphBLAS (GraphBLAST/Gunrock) = topic 18's regime question:
  frontiers ship, matrices stay resident.

## 8. GxB_Container — handing a Rust CSR to GraphBLAS without copying it

FalkorDB's Rust rewrite will own its adjacency as plain CSR arrays and call
GraphBLAS for the operations it has not rewritten. SuiteSparse 10.0.0 added
the door for that: **`GxB_Container`** (`Doc/ChangeLog:147–153`), a struct
with one slot per array of a `GrB_Matrix` (`p`, `h`, `b`, `i`, `x`, and `Y`
for the hypersparse hash). `GxB_Vector_load` points a slot at a caller's array
— readonly, so the caller keeps ownership — and
`GxB_load_Matrix_from_Container` moves the slots into the matrix: pointer
assignments only, "O(1) time" by the source's own comment
(`Source/container/GB_load_from_container.c:261`). Row pointers may be 64-bit
and column indices 32-bit, which is exactly this topic's `Csr`.

Measured on RMAT scale 14–20 (120,128 to 8,175,704 entries): load and unload
cost **0.12 µs at every size**; `GrB_Matrix_build` of the same entries
costs 386 → 4,582 µs in CSR order and 7,210 → 107,659 µs shuffled,
`extractTuples` 106 → 3,492 µs, and a plain `memcpy` of the CSR 19 → 2,126 µs.
The price of O(1) is that the library checks only lengths, not that indices are
sorted or in range. On the same matrices `GrB_mxv` against this topic's SpMV
kernel, on the Rust CSR in place: 3–4× slower with the JIT off (the generic
kernel), 1.2–1.7× faster with it on, and 1.4–7.0× faster with 11 threads
([notes.md](notes.md)). The chapter reads the source line by line and states
the ownership rules a Rust wrapper must follow:
[reading-gxb-container.md](reading-gxb-container.md).

## Experiments (`experiments/`)

| file | role |
|---|---|
| src/csr.rs | PROVIDED — CSR type, COO→CSR build, transpose, RMAT + uniform generators |
| src/spmv.rs | PROVIDED — row-parallel SpMV (f64) + (ANY,PAIR) bool variant |
| src/spgemm.rs | PROVIDED hash-Gustavson (HashMap SPA, slow-but-obvious); **STUB** dense-SPA Gustavson (scatter/gather workspace, the saxpy3 coarse task) |
| src/bfs.rs | PROVIDED scalar queue BFS oracle; **STUB** push (SpMSpV), pull (masked SpMV w/ early exit), and direction-optimizing switch |
| src/hyper.rs | PROVIDED — hypersparse row index; bench shows when 80 MB of rowptr disappears |
| src/bin/gb_bench.rs | PROVIDED — RMAT scale sweep: SpMV GB/s, SpGEMM variants, BFS push/pull/adaptive with per-level frontier trace |
| src/bin/gb_container.rs, src/gbffi.rs, shim/gb_shim.c, build.rs | PROVIDED — links a real SuiteSparse:GraphBLAS v10 install: Container load/unload vs `GrB_Matrix_build`/`extractTuples` vs `memcpy`, and `GrB_mxv` vs the Rust SpMV on the same seeded matrix. Prints `[skip — libgraphblas not found]` and exits 0 without an install (`GRAPHBLAS_DIR` or a standard prefix) |

```bash
cd topics/20-graphblas/experiments
cargo test         # oracle + provided green; stubs panic
cargo run --release --bin gb_bench
GRAPHBLAS_DIR=/path/to/install cargo run --release --bin gb_container
```

## M20 (capstone)

- [ ] sparse kernel core: CSR + hypersparse, SpMV/SpMSpV, masked
      dot-SpGEMM subset, (ANY,PAIR)/(PLUS,TIMES)/(MIN,PLUS) semirings
- [ ] delta-matrix layer over it (DP/DM + transposed pair, wait, the
      delta_mxm fold) replacing the M13 adjacency core
- [ ] LDBC bench vs reference `graph/src/graph/graphblas` layer;
      direction-optimizing BFS parity with LAGraph's α/β thresholds
- [ ] parallelize the kernels with rayon; document each OpenMP→rayon
      mapping decision (task slicing vs work-stealing, workspace
      ownership, when one thread wins) in notes.md

## Reading order

1. reading-davis-toms19.md — the system paper (+ v2 update)
2. reading-suitesparse-internals.md — formats, conform, saxpy3/dot3
3. reading-gustavson-spgemm.md — the '78 paper + Buluç-Gilbert survey
4. reading-beamer-sc12.md — direction-optimizing BFS
5. reading-lagraph.md — the algorithms as executable linear algebra
6. reading-falkordb-delta-matrix.md — then implement the stubs
7. reading-openmp-vs-rayon.md — saxpy3's OpenMP scheduling vs rayon
   work-stealing, before parallelizing the M20 kernels
8. reading-gxb-container.md — how a Rust-owned CSR crosses into GraphBLAS
   without a copy (the door a Rust CSR needs)
