(function () {
  "use strict";

  // 1. Live Shelf Mode countdown timers ([data-expires-at])
  function updateCountdowns() {
    var nowSec = Math.floor(Date.now() / 1000);
    var nodes = document.querySelectorAll("[data-expires-at]");
    nodes.forEach(function (node) {
      var expiresAt = parseInt(node.getAttribute("data-expires-at"), 10);
      if (!expiresAt) return;
      var remaining = expiresAt - nowSec;
      if (remaining <= 0) {
        node.textContent = "Expired";
        return;
      }
      var mins = Math.floor(remaining / 60);
      var secs = remaining % 60;
      node.textContent = mins + ":" + (secs < 10 ? "0" : "") + secs + " left";
    });
  }

  if (document.querySelector("[data-expires-at]")) {
    updateCountdowns();
    setInterval(updateCountdowns, 1000);
  }

  // 2. Tab switching on /register/{tag_id}
  var tabButtons = document.querySelectorAll("[data-tab-target]");
  if (tabButtons.length > 0) {
    tabButtons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var target = btn.getAttribute("data-tab-target");
        tabButtons.forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        document.querySelectorAll("[data-tab-panel]").forEach(function (panel) {
          panel.classList.toggle(
            "active",
            panel.getAttribute("data-tab-panel") === target
          );
        });
      });
    });
  }

  // 3. Manual tag tap form on /
  var manualForm = document.getElementById("manual-tap-form");
  if (manualForm) {
    manualForm.addEventListener("submit", function (evt) {
      evt.preventDefault();
      var input = document.getElementById("manual-tag-input");
      if (!input) return;
      var raw = (input.value || "").trim();
      if (!raw) return;
      // Allow pasting either a bare tag ID or a full URL like https://nfc.dangorman.io/t/abc12345
      var parts = raw.split("/t/");
      var tagId = parts.length > 1 ? parts[parts.length - 1] : raw;
      tagId = tagId.replace(/^\/+|\/+$/g, "").split(/[?#]/)[0];
      if (!tagId) return;
      window.location.href = "/t/" + encodeURIComponent(tagId);
    });
  }

  // 4. Copy Next URL stepper on /admin/provision
  var stepperDataEl = document.getElementById("unregistered-urls-json");
  if (stepperDataEl) {
    var urls = [];
    try {
      urls = JSON.parse(stepperDataEl.textContent || "[]");
    } catch (_err) {
      urls = [];
    }
    var idx = 0;
    var display = document.getElementById("stepper-current-url");
    var counter = document.getElementById("stepper-counter");
    var copyBtn = document.getElementById("stepper-copy-btn");
    var nextBtn = document.getElementById("stepper-next-btn");
    var testLink = document.getElementById("stepper-test-link");

    function renderStepper() {
      if (!display || !counter) return;
      if (urls.length === 0) {
        display.textContent = "No unregistered tags in this view.";
        counter.textContent = "0 / 0";
        if (copyBtn) copyBtn.disabled = true;
        if (nextBtn) nextBtn.disabled = true;
        if (testLink) testLink.style.display = "none";
        return;
      }
      var currentUrl = urls[idx];
      display.textContent = currentUrl;
      counter.textContent = idx + 1 + " / " + urls.length;
      if (testLink) {
        var parts = currentUrl.split("/t/");
        testLink.href = "/t/" + encodeURIComponent(parts[parts.length - 1]);
        testLink.style.display = "inline-flex";
      }
    }

    if (copyBtn) {
      copyBtn.addEventListener("click", function () {
        if (urls.length === 0) return;
        var currentUrl = urls[idx];
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(currentUrl).then(function () {
            copyBtn.textContent = "Copied!";
            setTimeout(function () {
              copyBtn.textContent = "Copy & Next";
            }, 900);
          });
        }
        if (idx < urls.length - 1) {
          idx += 1;
          renderStepper();
        }
      });
    }

    if (nextBtn) {
      nextBtn.addEventListener("click", function () {
        if (urls.length === 0) return;
        idx = (idx + 1) % urls.length;
        renderStepper();
      });
    }

    renderStepper();
  }
})();
