const target = document.querySelector('form[action="/auth/sign-in"] input[name="next"]');
if (target && target.value.startsWith('/sessions/') && window.location.hash) {
    target.value += window.location.hash;
}
