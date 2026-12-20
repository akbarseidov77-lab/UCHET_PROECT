const notice = document.querySelector("#retail-notice");
const currency = (value, code) =>
	new Intl.NumberFormat("ru-RU", { style: "currency", currency: code }).format(value);

async function rpc(method, options = {}) {
	const response = await fetch("/api/method/" + method, options);
	const payload = await response.json();
	if (!response.ok) {
		throw new Error(payload.message?.error?.message ?? "Не удалось выполнить операцию.");
	}
	return payload.message;
}

async function cashier(method, params = {}) {
	return rpc("retail_management.cashier." + method + "?" + new URLSearchParams(params));
}

function showError(error) {
	notice.textContent = error instanceof TypeError ? "Нет связи с сервером. Повторите запрос." : error.message;
	notice.hidden = false;
}

document.querySelector("#retail-logout").addEventListener("click", async () => {
	try {
		await rpc("logout", {
			method: "POST",
			headers: { "X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content },
		});
		location.assign("/login");
	} catch (error) {
		showError(error);
	}
});

function tenderLabel(value) {
	return (value || "").replace(/^(Наличные|Карта|СБП|Перевод на карту) (магазина|RT2)$/iu, "$1");
}
