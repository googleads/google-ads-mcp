# Publishing releases

This guide is for maintainers releasing `google-ads-mcp` to PyPI and GitHub
Releases.

The GitHub Actions release workflow (`.github/workflows/release.yml`) validates
package metadata, verifies wheel and source distribution contents on pull
requests and `vX.Y.Z` tags, and creates a notes-only **draft** GitHub Release
when a production tag is pushed. PyPI publication is handled externally by
Google maintainers rather than from GitHub Actions. Do not store PyPI tokens or
passwords in GitHub.

## Publish a production release

### Prepare the version

1. Choose a new, unused `X.Y.Z` version that follows PEP 440.
2. Create a pull request that updates `project.version` in `pyproject.toml`.
3. Wait for all required CI and packaging validation checks to pass.
4. Merge the version pull request into `main`.
5. Confirm that the version does not already exist on PyPI.

### Create the release tag

From an up-to-date `main`, create and push an annotated tag:

```shell
git switch main
git pull --ff-only
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```

Do not create the tag on an unmerged commit. Do not move or reuse a tag after it
has been pushed.

The release workflow rejects a production tag unless all of these conditions
hold:

- the tag uses the exact `vX.Y.Z` format;
- it is an annotated tag;
- `X.Y.Z` matches `project.version` in `pyproject.toml`; and
- the tagged commit is an ancestor of `origin/main`.

### Publish to PyPI and finalize the GitHub Release

1. Confirm that the **Release** GitHub Actions workflow succeeds on the tag:
   - **Build and validate distributions** builds and checks the wheel and sdist.
   - **Draft GitHub Release** creates a notes-only draft GitHub Release for
     `vX.Y.Z` (without attaching wheel or sdist assets).
2. Publish the tagged `vX.Y.Z` release to PyPI via Google's external release
   process for maintainers.
3. Verify the wheel and source distribution on PyPI.
4. Install and verify the exact published version:

   ```shell
   pipx run --spec "google-ads-mcp==X.Y.Z" google-ads-mcp
   ```

5. Review the auto-generated notes on the draft GitHub Release and publish it
   once the PyPI release is live.

## Failure recovery

- **Failure before PyPI publication:** fix the issue via a pull request on
  `main`, choose a new version, and create a new annotated tag. Do not move a
  pushed release tag.
- **PyPI succeeded but Draft GitHub Release failed:** use **Re-run failed jobs**
  in GitHub Actions (the job skips creation if the release already exists), or
  create the GitHub Release manually for `vX.Y.Z`.
- **Defective published version:** yank it on PyPI when appropriate and publish
  a corrected version. PyPI distributions cannot be overwritten.

## Troubleshooting

| Symptom | Likely cause | Resolution |
| --- | --- | --- |
| Production validation rejects the tag | The tag is lightweight, mismatches `project.version`, or is not an ancestor of `origin/main` | Merge the version change into `main` first, then create a new annotated tag on the merged commit. |
| Draft GitHub Release step logs that the release already exists | A GitHub Release (draft or published) already exists for `vX.Y.Z` | Inspect the existing release in GitHub and edit or publish it manually. |
| PyPI reports a version already exists | The version was already uploaded to PyPI | Choose a new version in `pyproject.toml`, merge to `main`, and create a new tag. |
