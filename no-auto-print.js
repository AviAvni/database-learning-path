// mdbook's print.html calls window.print() on load. In CI, mdbook-pdf prints the
// same page over DevTools, and Chrome refuses a second print while the first is
// pending ("Page is already being printed"). Readers' browsers are unaffected.
if (/HeadlessChrome/.test(navigator.userAgent)) {
    window.print = () => {};
}
