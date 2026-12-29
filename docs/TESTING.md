# Manual test checklist

Run the install script again and reload the extension first.

- [ ] A file over 200 MB downloads from the browser; its checksum matches
- [ ] The browser copy shows as paused, then disappears on completion
- [ ] Pause, wait 10 seconds, resume: the file completes and is correct
- [ ] Cancel: the download also disappears from the browser
- [ ] Stop the host process mid-download: the browser copy resumes
- [ ] Add URL works with a direct link; a broken link shows "Failed"
- [ ] Delete one item, then several, with and without the Recycle Bin
- [ ] Download the same file twice: the second gets a new name
- [ ] Turn interception off in the popup: the browser downloads normally
