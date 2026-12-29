# Separating evidence retrieval from answer changes

The old normalizer could turn Boston into Seattle when the retrieved sentence said John traveled from Boston to Chicago. Matching Chicago alone was enough. Twelve synthetic cases cover changed entities, conflicting accounts and absent evidence. The runner now scores the original answer. Only offline comparisons use the historical rules.

## Matched retrieval run

The [recorded output](controls/ironmem-052.json) includes the dataset checksum. The tested revisions are the IronMem 0.5.2 candidate based on `4e3b356` and harness 0.2.0 based on `168aa70`. The [README](README.md#tools-and-locations) gives the commands.

The local worker stored 5,882 turns in a disposable database with separate projects for each conversation. Each question retrieved up to 25 turns by keyword. The hint arm combined the original and supplemental rankings by reciprocal rank fusion and kept the same 25-turn budget. The historical GPU run used a different retrieval configuration.

For each of 1,540 category 1 through 4 questions, the answerer picked the sentence sharing the most distinct words of at least three characters with the question. Ties favor earlier sentences. Both scoring paths received that same sentence. The exact judge folds case, collapses whitespace and ignores trailing sentence punctuation. Token F1 measures word overlap with the reference, averaged over questions.

| Configuration | Evidence found at 25 | Raw exact | Final exact | Raw F1 | Final F1 | Changes | Corrections | Regressions |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline | 1,387/2,354 (58.92%) | 0% | 0% | 7.61% | 7.61% | 0 | 0 | 0 |
| Hints only | 1,349/2,354 (57.31%) | 0% | 0% | 7.23% | 7.23% | 0 | 0 | 0 |
| Historical rewrites only | 1,387/2,354 (58.92%) | 0% | 5.97% | 7.61% | 13.61% | 128 | 92 | 0 |
| Both | 1,349/2,354 (57.31%) | 0% | 5.84% | 7.23% | 13.10% | 126 | 90 | 0 |

Recall counts distinct reference turn IDs within each question. Four questions lacked labels and count only toward answer metrics. Corrections and regressions count changes in exact-match status. The second run added token F1 and reproduced all original counts.

The sentence selector never matched a reference exactly. It serves as a control for the rewrite rules. These numbers cannot predict model accuracy. Rewriting increased exact matches without retrieving another turn.

## Historical answer audit

The [paired replay](controls/historical-traces.json) uses saved before and after text from the July artifact. Of 1,540 scored answers, 125 changed. Exact matches rose from 233 (15.13%) to 337 (21.88%), with 106 corrections and two regressions by this judge. The artifact lacks the turn mapping needed to compute recall. The original model judge scored the final answers. Its raw-answer score remains unknown.

Keep 72.4% labeled as a historical result. Reserve fresh questions outside the tuning set for an independent evaluation. Freeze the corpus, question IDs, retrieval budget, answerer and judge before that run. Report retrieval recall alongside raw accuracy and keep any diagnostic transformations separate.
