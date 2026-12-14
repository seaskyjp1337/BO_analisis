window.exportarTablaPortapapeles = async function (containerId, logoDataUrl, esOscuro) {
    try {
        if (typeof html2canvas === 'undefined') {
            return { ok: false, msg: 'No se pudo cargar html2canvas en el navegador.' };
        }
        const wrapper = document.getElementById(containerId);
        if (!wrapper) {
            return { ok: false, msg: 'No se encontró la tabla a exportar.' };
        }
        const tableEl = wrapper.querySelector('table.q-table') || wrapper.querySelector('table');
        if (!tableEl || tableEl.querySelectorAll('tbody tr').length === 0) {
            return { ok: false, msg: 'No hay filas visibles para exportar.' };
        }

        if (document.fonts && document.fonts.ready) {
            await document.fonts.ready;
        }

        const bgColor = esOscuro ? '#171717' : '#FFFFFF';
        const borderColor = esOscuro ? '#2A2A2A' : '#E6E6E6';
        const textColor = esOscuro ? '#F5F5F5' : '#111111';

        const esTablaBeneficio = containerId === 'tabla-beneficio-export';
        const primeraCol = esTablaBeneficio ? tableEl.querySelector('thead tr th:first-child') : null;
        const anchoColDesplegable = primeraCol ? primeraCol.getBoundingClientRect().width : 0;

        const rect = tableEl.getBoundingClientRect();
        const anchoTabla = Math.ceil(Math.max(tableEl.scrollWidth, rect.width) - anchoColDesplegable);

        // Medimos las dimensiones reales de cada píldora antes de clonar
        const origBadges = Array.from(tableEl.querySelectorAll('.fx-badge-dpt, .fx-badge-info'));
        const badgeMetrics = origBadges.map((el) => {
            const r = el.getBoundingClientRect();
            const cs = window.getComputedStyle(el);
            return {
                width: r.width,
                height: r.height,
                bg: cs.backgroundColor,
                color: cs.color,
                radius: cs.borderRadius
            };
        });

        // Clonamos únicamente la tabla (desde encabezado hasta la última fila)
        const host = document.createElement('div');
        host.style.position = 'fixed';
        host.style.left = '-100000px';
        host.style.top = '0';
        host.style.width = anchoTabla + 'px';
        host.style.backgroundColor = bgColor;
        host.style.padding = '0';
        host.style.margin = '0';
        host.style.zIndex = '-9999';

        const clone = tableEl.cloneNode(true);
        clone.style.width = anchoTabla + 'px';
        clone.style.margin = '0';
        clone.style.backgroundColor = bgColor;

        // En Beneficio x Vendedor quitamos la primera columna (botón desplegable) y sus subfilas de detalle
        if (esTablaBeneficio) {
            clone.querySelectorAll('tbody tr.bg-transparent').forEach((subTr) => subTr.remove());
            clone.querySelectorAll('tr').forEach((tr) => {
                if (tr.children.length > 0) {
                    tr.children[0].remove();
                }
            });
        }

        // Corregimos el alineado vertical de las píldoras en el clon para evitar desfase en html2canvas
        const cloneBadges = clone.querySelectorAll('.fx-badge-dpt, .fx-badge-info');
        cloneBadges.forEach((badge, idx) => {
            const m = badgeMetrics[idx];
            badge.style.display = 'inline-flex';
            badge.style.alignItems = 'center';
            badge.style.justifyContent = 'center';
            badge.style.lineHeight = '1';
            badge.style.verticalAlign = 'middle';
            badge.style.paddingTop = '0px';
            badge.style.paddingBottom = '1px';
            if (m && m.height > 0) {
                badge.style.height = m.height + 'px';
                badge.style.minWidth = m.width + 'px';
                badge.style.backgroundColor = m.bg;
                badge.style.color = m.color;
                badge.style.borderRadius = m.radius;
            }
        });

        host.appendChild(clone);
        document.body.appendChild(host);

        let tableCanvas;
        try {
            tableCanvas = await html2canvas(clone, {
                backgroundColor: bgColor,
                scale: 2,
                useCORS: true,
                logging: false,
                width: anchoTabla,
                windowWidth: anchoTabla
            });
        } finally {
            document.body.removeChild(host);
        }

        // Creamos el lienzo final añadiendo una franja inferior con CONFIDENTIAL y el logo SVG semitransparente
        const scale = 2;
        const footerH = 46 * scale;
        const padX = 16 * scale;

        const outCanvas = document.createElement('canvas');
        outCanvas.width = tableCanvas.width;
        outCanvas.height = tableCanvas.height + footerH;

        const ctx = outCanvas.getContext('2d');
        ctx.fillStyle = bgColor;
        ctx.fillRect(0, 0, outCanvas.width, outCanvas.height);

        // Dibujamos la tabla capturada
        ctx.drawImage(tableCanvas, 0, 0);

        // Línea separadora sutil antes del pie
        ctx.strokeStyle = borderColor;
        ctx.lineWidth = 1 * scale;
        ctx.beginPath();
        ctx.moveTo(0, tableCanvas.height + 0.5 * scale);
        ctx.lineTo(outCanvas.width, tableCanvas.height + 0.5 * scale);
        ctx.stroke();

        // Marca de agua en la esquina inferior derecha: CONFIDENTIAL + Logo SVG semitransparente
        ctx.save();
        ctx.globalAlpha = 0.24;

        let rightCursor = outCanvas.width - padX;
        const centerY = tableCanvas.height + (footerH / 2);

        if (logoDataUrl) {
            await new Promise((resolve) => {
                const img = new Image();
                img.onload = () => {
                    const targetH = 22 * scale;
                    const ratio = (img.naturalWidth && img.naturalHeight)
                        ? (img.naturalWidth / img.naturalHeight)
                        : 4.5;
                    const targetW = targetH * ratio;
                    ctx.drawImage(img, rightCursor - targetW, centerY - (targetH / 2), targetW, targetH);
                    rightCursor -= (targetW + 14 * scale);
                    resolve();
                };
                img.onerror = () => resolve();
                img.src = logoDataUrl;
            });
        }

        ctx.fillStyle = textColor;
        ctx.font = `bold ${14 * scale}px "Presto MM Text Pro", -apple-system, BlinkMacSystemFont, sans-serif`;
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        ctx.fillText('CONFIDENTIAL', rightCursor, centerY + 1 * scale);
        ctx.restore();

        const blob = await new Promise((resolve) => outCanvas.toBlob(resolve, 'image/png'));
        if (!blob) {
            return { ok: false, msg: 'No se pudo generar la imagen PNG.' };
        }

        if (navigator.clipboard && window.ClipboardItem) {
            await navigator.clipboard.write([
                new ClipboardItem({ 'image/png': blob })
            ]);
            return { ok: true, msg: 'Imagen copiada al portapapeles.' };
        }
        return { ok: false, msg: 'El portapapeles de imágenes no está disponible en este entorno.' };
    } catch (err) {
        return { ok: false, msg: String(err && err.message ? err.message : err) };
    }
};

// Alias retrocompatible
window.exportarTablaAttachPortapapeles = function (logoDataUrl, esOscuro) {
    return window.exportarTablaPortapapeles('tabla-attach-export', logoDataUrl, esOscuro);
};