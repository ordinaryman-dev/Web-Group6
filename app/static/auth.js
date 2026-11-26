/* Login background interaction: switch images manually with the buttons or arrow keys, with no autoplay carousel; authentication is not handled here. */
/* Auth background gallery: manual previous/next only, no autoplay. */
(function () {
  "use strict";

  const slides = Array.prototype.slice.call(document.querySelectorAll(".auth-slide"));
  if (slides.length < 2) {
    return;
  }

  let index = 0;
  const prev = document.querySelector(".auth-prev");
  const next = document.querySelector(".auth-next");

  function render() {
    slides.forEach(function (slide, position) {
      slide.classList.toggle("is-active", position === index);
      slide.classList.toggle("is-before", position < index);
      slide.classList.toggle("is-after", position > index);
    });
  }

  function go(step) {
    index = (index + step + slides.length) % slides.length;
    render();
  }

  if (prev) {
    prev.addEventListener("click", function () { go(-1); });
  }
  if (next) {
    next.addEventListener("click", function () { go(1); });
  }

  document.addEventListener("keydown", function (event) {
    if (event.key === "ArrowLeft") {
      go(-1);
    } else if (event.key === "ArrowRight") {
      go(1);
    }
  });

  render();
})();
