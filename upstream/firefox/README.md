# Fixing the gaps in Firefox

Nepenthe can't delete everything a site leaves behind, because Firefox's extension API can't (see "What it can't erase" in the main README). This branch holds the work to fix that in Firefox itself: two draft patches and the notes behind them.

Nothing here ships in the extension. Nothing has been submitted to Mozilla.

## Status

As of 12 December 2026:

- Six existing Bugzilla bugs have a vote each: 1526246, 1535763, 1715823, 1418362, 1632796 and 1531276.
- [Bug 1535763](https://bugzilla.mozilla.org/show_bug.cgi?id=1535763), "browsingData should clear all storage areas", has a reproduction (comment 6) and a patch offer (comment 7): "I'd like to add an opt-in `siteData` type that calls `deleteDataFromSite`, leaving existing types unchanged. Would you take that patch?" No maintainer has replied.
- [Bug 2044376](https://bugzilla.mozilla.org/show_bug.cgi?id=2044376) has Nepenthe's use case in comment 7.
- Both patches here are drafts for reference. They pass against an artifact build of Firefox at `935724ec422a`.

## Plan

1. Wait for a maintainer's answer on bug 1535763.
2. Read the drafts, then write the patch to submit by hand on the clean branch.
3. Review and test that version, then submit it with `moz-phab`.
4. File a new bug for patch 2 once patch 1 has an answer, so the first reply isn't about scope.

## Why an extension can't do it today

`browsingData.remove` with `localStorage` or `indexedDB` calls `Services.qms.clearStoragesForClient` once per origin, for the `ls` or `idb` client only. Cache API data, the origin private file system and the origin's folder are never asked for. Firefox's own settings call `Services.clearData`, which removes all of it. It's a gap in how the API was wired in 2017, not a security boundary.

## Patch 1: `siteData` data type

`0001-siteData-draft.patch`. This is the offer made on bug 1535763.

`browsingData.remove(options, { siteData: true })` clears all of a site's storage through `nsIClearDataService` with `CLEAR_DOM_STORAGES`: local storage, IndexedDB, Cache API, the origin private file system, service workers, push subscriptions and reports. Existing data types are unchanged.

- With `hostnames`, each hostname is widened to its site with `Services.eTLD.getSchemelessSiteFromHost` and cleared with `deleteDataFromSite`. That also removes third-party storage partitioned under the site.
- Without `hostnames`, `deleteData` clears every website's storage. Storage of extensions and of Firefox's own pages is left alone, because the service only matches `http`, `https` and `file` origins.
- `since` is rejected. `cookieStoreId` is rejected by the existing check in `doRemoval`.
- A failure reported by the service rejects the promise.

Files: `ext-browsingData.js` (+37), `browsing_data.json` (+5), a new mochitest `test_ext_browsingData_siteData.html` with its page `file_siteData.html`, and `mochitest-common.toml` (+7).

The test stores local storage, IndexedDB and a Cache API entry on `example.com`, `test1.example.com` and `example.org`, then lists origins with `Services.qms.listOrigins`. Clearing `test1.example.com` leaves only `example.org`. Clearing everything leaves none, and the extension's own `storage.local` value survives.

Control: the same test with `localStorage`, `indexedDB` and `serviceWorkers` in place of `siteData` fails, with the folders still there.

### What a reviewer will question

1. A hostname clears its whole site: `mail.example.com` clears `example.com`. The per-host call that avoids this is marked deprecated.
2. What "site data" covers. `CLEAR_DOM_STORAGES` leaves cookies, permissions and HSTS to other types.
3. `since` and `cookieStoreId` could be supported later. Refusing them keeps the patch small.
4. Not tested: third-party storage partitioned under a site, and the origin private file system.

## Patch 2: `forgetSite` method

`0002-forgetSite-draft.patch`, stacked on patch 1. It needs its own bug.

`browsingData.forgetSite(hostname)` calls `ForgetAboutSite.removeDataFromBaseDomain`, the module behind Firefox's "Forget About This Site". It clears history, downloads, cookies, cache, storage, permissions, per-site settings, HSTS, certificate exceptions and bounce-tracking state, for the whole site.

Files: `ext-browsingData.js` (+7), `browsing_data.json` (+21), a new mochitest `test_ext_browsingData_forgetSite.html` and its line in `mochitest-common.toml`.

The test sets an HSTS record and a location permission on the same three hosts, forgets `test1.example.com`, and checks that `example.com` and `test1.example.com` lose both and `example.org` keeps both.

### What a reviewer will question

1. It deletes history and cookies too. That is what "Forget About This Site" means, and it is the largest thing being asked for.
2. It is all or nothing. Nepenthe would call it only for sites that have fully expired, and keep using the separate types for sites on the keep list.
3. It takes one hostname. An array would be easy to add.
4. The test doesn't check history, cookies or storage. Mozilla's own tests for the module cover those.
5. An xpcshell test can't be used: the bounce-tracking service doesn't start there, so the call reports a failure.

## Why two patches

Patch 1 is exactly what was offered on the bug. Folding "forget everything" into it would change the offer after it was made, on a bug where the maintainers' stated worry is extensions deleting more than users expect. As a separate patch, the storage fix can land even if the larger one stalls.

## Mozilla's process

- Source is on GitHub at `mozilla-firefox/firefox`. Review is on Phabricator, submitted with `moz-phab`. That needs two-factor authentication on the Bugzilla account and a Phabricator API token.
- Commit messages take the form `Bug NNNNNN - Description. r?reviewer`. `./mach file-info reviewers <file>` suggests reviewers.
- `docs/contributing/ai-coding.md` allows AI tools and has no disclosure requirement. It requires understanding and being able to explain every change, and reviewing the whole patch before asking for review. The drafts here were written with Claude; the plan above meets the policy by rewriting and reviewing by hand.

## Working copy

The checkout is at `~/src/3rdparty/firefox`, with build tools in `~/.mozbuild`.

- `sitedata-draft`: patch 1.
- `forgetsite-draft`: patch 2, on top of patch 1.
- `browsingdata-sitedata`: clean, for the version to submit.

`mach` needs Python 3.10 or newer. `mozconfig` holds `ac_add_options --enable-artifact-builds`, so nothing is compiled.

```bash
./mach build
./mach test --headless toolkit/components/extensions/test/mochitest/test_ext_browsingData_siteData.html
./mach test --headless toolkit/components/extensions/test/mochitest/test_ext_browsingData_forgetSite.html
./mach lint toolkit/components/extensions
```

To apply the drafts to a fresh checkout:

```bash
git am /path/to/nepenthe/upstream/firefox/0001-siteData-draft.patch /path/to/nepenthe/upstream/firefox/0002-forgetSite-draft.patch
```

## Until Firefox changes

`tools/deep_clean.py` on `main` removes the same data from the profile directly while Firefox is closed. See "Deep clean" in the main README.
