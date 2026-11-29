/**
 * AURA / CourseStore — Demo cart (client-side, localStorage)
 * Cart contents are pre-purchase, single-device state: a set of product IDs.
 * cart_add / cart_remove fire through the existing SmartTracker pipeline —
 * same mechanism as course_view / course_click.
 */
(function (global) {
  'use strict';

  const CART_KEY = 'aura_cart_v1';

  function getCart() {
    try {
      const raw = global.localStorage.getItem(CART_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function saveCart(cart) {
    try {
      global.localStorage.setItem(CART_KEY, JSON.stringify(cart));
    } catch (e) {
      /* storage unavailable — cart is best-effort */
    }
    updateCartBadge();
  }

  function addToCart(productId, title) {
    const cart = getCart();
    const id = Number(productId);
    if (!cart.includes(id)) {
      cart.push(id);
      saveCart(cart);
      if (global.SmartTracker) {
        SmartTracker.track('cart_add', { product_id: id, course_id: id, title: title || '' });
      }
    }
    updateCartBadge();
  }

  function removeFromCart(productId) {
    const id = Number(productId);
    const cart = getCart().filter((x) => x !== id);
    saveCart(cart);
    if (global.SmartTracker) {
      SmartTracker.track('cart_remove', { product_id: id, course_id: id, title: '' });
    }
    updateCartBadge();
  }

  function has(productId) {
    return getCart().includes(Number(productId));
  }

  function updateCartBadge() {
    const badge = document.getElementById('cartCount');
    if (badge) badge.textContent = String(getCart().length);
  }

  // Delegated handlers — no inline onclick anywhere.
  document.addEventListener('click', function (e) {
    const addBtn = e.target.closest('[data-cart-add]');
    if (addBtn) {
      addToCart(addBtn.getAttribute('data-cart-add'), addBtn.getAttribute('data-cart-title') || '');
      addBtn.textContent = 'In cart ✓';
      addBtn.disabled = true;
      if (global.AURA_UI) AURA_UI.toast('Added to cart', 'success');
      return;
    }
    const removeBtn = e.target.closest('[data-cart-remove]');
    if (removeBtn) {
      removeFromCart(removeBtn.getAttribute('data-cart-remove'));
      if (global.AURA_UI) AURA_UI.toast('Removed from cart', 'info');
    }
  });

  global.AURA_CART = { getCart, addToCart, removeFromCart, has, updateCartBadge };
  document.addEventListener('DOMContentLoaded', updateCartBadge);
})(window);
