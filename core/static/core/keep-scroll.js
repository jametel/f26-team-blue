// Keep the reader's place when a button posts a form and the page reloads.
// Django answers each POST with a redirect back to the same page, which would
// otherwise start at the top. Any confirmation message is shown as a toast at
// the bottom of the screen, because the page no longer opens at the top where
// the message list sits.
(function () {
    'use strict';
    var KEY = 'rhythmiq:scroll';
    var MAX_AGE_MS = 60000;

    function showMessagesAsToast() {
        var list = document.querySelector('.messages');
        if (!list) { return; }
        list.classList.add('messages-toast');
        var hasError = list.querySelector('li.error, li.warning') !== null;
        var hide = function () { list.classList.add('is-hidden'); };
        list.addEventListener('click', hide);
        window.setTimeout(hide, hasError ? 10000 : 5000);
    }

    var saved = null;
    try {
        saved = JSON.parse(window.sessionStorage.getItem(KEY) || 'null');
        window.sessionStorage.removeItem(KEY);
    } catch (error) {
        saved = null;
    }

    if (saved && saved.path === window.location.pathname
            && Date.now() - saved.at < MAX_AGE_MS && saved.y > 0) {
        if ('scrollRestoration' in window.history) {
            window.history.scrollRestoration = 'manual';
        }
        var restore = function () {
            // Jump straight there; the site's smooth-scroll CSS would otherwise
            // animate down from the top.
            var root = document.documentElement;
            var previous = root.style.scrollBehavior;
            root.style.scrollBehavior = 'auto';
            window.scrollTo(0, saved.y);
            root.style.scrollBehavior = previous;
        };
        restore();
        // Images and fonts can change the page height after first paint.
        window.addEventListener('load', restore);
        showMessagesAsToast();
    }

    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!(form instanceof HTMLFormElement)) { return; }
        if ((form.getAttribute('method') || 'get').toLowerCase() !== 'post') { return; }
        if (form.target && form.target !== '_self') { return; }
        try {
            window.sessionStorage.setItem(KEY, JSON.stringify({
                path: window.location.pathname,
                y: window.scrollY,
                at: Date.now(),
            }));
        } catch (error) {
            // Private browsing can block storage; the page then opens at the top as before.
        }
    }, true);
})();
