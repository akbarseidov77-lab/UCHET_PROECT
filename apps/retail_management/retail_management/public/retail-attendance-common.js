window.RetailAttendance = (() => {
	const keys = ["visitors", "fittings", "buyers"];
	const labels = { visitors: "Посетители", fittings: "Примерившие одежду", buyers: "Покупатели" };
	function node(tag, text) {
		const element = document.createElement(tag);
		if (text !== undefined) element.textContent = text;
		return element;
	}
	async function call(module, method, params = {}, write = false) {
		const response = await fetch(
			"/api/method/retail_management." +
				module +
				"." +
				method +
				(write ? "" : "?" + new URLSearchParams(params)),
			write
				? {
						method: "POST",
						headers: {
							"Content-Type": "application/json",
							"X-Frappe-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content,
						},
						body: JSON.stringify(params),
				  }
				: { cache: "no-store" }
		);
		const body = await response.json();
		if (!response.ok) {
			const error = body.message?.error;
			throw Object.assign(new Error(error?.message || "Данные недоступны."), {
				code: error?.code,
				status: response.status,
			});
		}
		return body.message;
	}
	function read(input) {
		if (!input.reportValidity()) throw new Error("Проверьте введённое число.");
		return input.value === "" ? null : input.valueAsNumber;
	}
	const text = (error) =>
		error instanceof TypeError ? "Нет связи с сервером. Повторите попытку." : error.message;
	return { keys, labels, node, call, read, text };
})();
