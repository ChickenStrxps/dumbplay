# Project guide

Pull and check the repo-local shared identity, then run `bash tools/ci_checks.sh`. Keep tokens and local runtime data out of the repository. Preserve the localhost binding and explain compatibility limits accurately. Make small verified changes directly to main. Larger changes use a PR with Before and After images, independent review, and green checks; rebase on `origin/main` and land with `git push origin HEAD:main`, never the merge button or `gh pr merge`.
