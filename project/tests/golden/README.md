# Golden documents

Each folder here is one QA'd document that becomes a permanent regression test:

```
project/tests/golden/<doc_id>/
    <anything>.pptx     QA'd corrected deck            (optional)
    <anything>.xml      QA'd reference XML             (optional)
    input/<doc_id>.pdf  source PDF                     (optional, enables the repair test)
    input/<doc_id>_errors.pptx  deck to be corrected   (optional, enables the repair test)
    ir.json             saved extraction of the PDF    (optional, makes the repair test fast)
```

`pytest project/tests/test_golden_documents.py` then

* repairs `input/*_errors.pptx` from `ir.json` and compares the result with the QA'd deck, and
* compares any produced output in the folder named by `DOCUSYNC_GOLDEN_OUTPUT`
  (`<doc_id>.pptx`, `<doc_id>.xml`) with the QA'd files.

The accepted number of differing slides per document is stored in
`expected.json` (`{"slides_with_differences": 0}`); the test fails when a change
makes a document worse than that.

Organizer documents are confidential. Folders placed here are ignored by git
unless you add them deliberately.
