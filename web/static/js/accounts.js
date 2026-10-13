"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const errors = document.querySelector("[data-form-errors]");
  if (errors && !window.location.hash) errors.focus();
});
