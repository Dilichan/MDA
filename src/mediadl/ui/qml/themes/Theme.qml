pragma Singleton
import QtQuick
import MdaTheme

/*
    Единая палитра, типографика и метрики интерфейса.

    Значения приходят из набора оформления (`resources/themes/<набор>/theme.json`
    и наборы пользователя в каталоге данных). Здесь остаётся только выбор
    стороны — светлой или тёмной — и производные цвета, которые считаются
    из базовых.

    Имена свойств менять нельзя: на них завязаны все 36 файлов интерфейса.
    Новый цвет добавляется и сюда, и в theme.json одновременно.

    Тема переключается свойством `dark`, акцент — свойством `accent`; оба
    выставляет контроллер приложения. Все цвета анимированы, поэтому
    переключение выглядит плавно.
*/
QtObject {
    id: theme

    property bool dark: true

    // Цвет, выбранный пользователем. Ставит контроллер приложения.
    property color accentBase: side.accentDefault

    // Что с ним делать: static — ничего, rgb — вести по кругу, pulse —
    // менять яркость. Ставит тот же контроллер.
    property string accentMode: "static"

    // Сколько длится вдох и выдох пульсации вместе, в секундах.
    property real accentPulseSeconds: 2.4

    /*
        Видно ли окно. Ставит Main.qml.

        Живой акцент перекрашивает весь интерфейс: на него завязаны рамки,
        кнопки, полосы прогресса и значки во всех разделах. Считать эти
        цвета для свёрнутого в трей окна значит греть процессор за просто
        так — ровно то, за что уже поплатились полосы прогресса на
        закрытых страницах. Вне экрана акцент замирает на выбранном цвете.
    */
    property bool visibleNow: true

    readonly property bool accentLive: accentMode !== "static" && visibleNow

    readonly property color accent: accentLive ? motion.color : accentBase

    /*
        Движение акцента. Отдельным объектом, чтобы фаза не пересчитывалась,
        когда режим обычный: таймер тогда просто стоит.

        Шаг — 60 мс, а не кадр. Цвет меняется плавно и на семнадцати
        обновлениях в секунду, а перерисовка интерфейса стоит дороже самой
        анимации: разница между 17 и 60 кадрами здесь — это разница между
        заметным и незаметным расходом.
    */
    readonly property QtObject motion: QtObject {
        id: motion

        property real phase: 0

        // Полный круг по цветам — 12 секунд; пульсацию задаёт пользователь.
        readonly property real period: theme.accentMode === "rgb"
                                       ? 12000
                                       : Math.max(500, theme.accentPulseSeconds * 1000)

        // 0 → 1 → 0 без рывка на стыке: пульсация должна дышать, а не мигать.
        readonly property real wave: 0.5 - 0.5 * Math.cos(phase * 2 * Math.PI)

        readonly property color color: theme.accentMode === "rgb"
            ? Qt.hsva(phase,
                      Math.max(0.45, theme.accentBase.hsvSaturation),
                      Math.max(0.55, theme.accentBase.hsvValue), 1)
            : Qt.hsva(theme.accentBase.hsvHue,
                      theme.accentBase.hsvSaturation,
                      Math.min(1, theme.accentBase.hsvValue * (0.62 + 0.5 * wave)), 1)

        readonly property Timer driver: Timer {
            interval: 60
            repeat: true
            running: theme.accentLive
            onTriggered: motion.phase = (motion.phase + interval / motion.period) % 1
        }
    }

    // Набор целиком. Загрузчик гарантирует, что здесь всегда полный набор
    // значений: сломанный набор пользователя заменяется встроенным.
    readonly property var pack: ThemeSource.tokens

    readonly property QtObject side: QtObject {
        readonly property var c: theme.pack.colors
        readonly property var s: theme.dark ? c.dark : c.light
        readonly property color accentDefault: c.accent
    }

    // ------------------------------------------------------------ палитра

    readonly property color background:   side.s.background
    readonly property color surface:      side.s.surface
    readonly property color surfaceAlt:   side.s.surfaceAlt
    readonly property color surfaceHover: side.s.surfaceHover
    readonly property color elevated:     side.s.elevated
    readonly property color border:       side.s.border
    readonly property color borderStrong: side.s.borderStrong

    readonly property color text:         side.s.text
    readonly property color textMuted:    side.s.textMuted
    readonly property color textFaint:    side.s.textFaint
    readonly property color accentForeground: side.c.accentForeground

    readonly property color success:      side.s.success
    readonly property color warning:      side.s.warning
    readonly property color danger:       side.s.danger
    readonly property color info:         side.s.info

    readonly property color accentSoft:   Qt.rgba(accent.r, accent.g, accent.b, dark ? 0.18 : 0.12)
    readonly property color accentHover:  Qt.lighter(accent, dark ? 1.12 : 1.06)
    readonly property color accentPress:  Qt.darker(accent, 1.12)
    readonly property color successSoft:  Qt.rgba(success.r, success.g, success.b, 0.15)
    readonly property color dangerSoft:   Qt.rgba(danger.r, danger.g, danger.b, 0.15)
    readonly property color warningSoft:  Qt.rgba(warning.r, warning.g, warning.b, 0.15)

    readonly property color shadow:       Qt.rgba(0, 0, 0, dark ? 0.55 : 0.13)
    readonly property color overlay:      Qt.rgba(0, 0, 0, dark ? 0.62 : 0.38)
    readonly property color scrim:        Qt.rgba(0, 0, 0, 0.25)

    // Готовые варианты акцента для настроек — их задаёт набор.
    readonly property var accentPresets: side.c.accentPresets

    // ------------------------------------------------------------ типографика

    // Первое семейство из набора, которое есть на машине. Шрифт может быть
    // приложен к набору файлом — тогда его уже загрузил FontLoader.
    function pick(families) {
        const installed = Qt.fontFamilies();
        for (let i = 0; i < families.length; ++i) {
            if (installed.indexOf(families[i]) !== -1)
                return families[i];
        }
        return families.length > 0 ? families[families.length - 1] : "sans-serif";
    }

    readonly property string fontFamily: pick(pack.fonts.text)
    readonly property string displayFamily: pick(pack.fonts.display)
    readonly property string monoFamily: pick(pack.fonts.mono)

    readonly property int fontTiny: pack.type.tiny
    readonly property int fontSmall: pack.type.small
    readonly property int fontBody: pack.type.body
    readonly property int fontMedium: pack.type.medium
    readonly property int fontLarge: pack.type.large
    readonly property int fontTitle: pack.type.title
    readonly property int fontDisplay: pack.type.display

    // Начертания. Числом, а не именем Qt: переменный шрифт понимает любой
    // вес, и набор вправе сделать интерфейс легче или тяжелее.
    readonly property int weightRegular: pack.type.weightRegular
    readonly property int weightMedium: pack.type.weightMedium
    readonly property int weightBold: pack.type.weightBold

    // ------------------------------------------------------------ метрики

    readonly property int spacingTiny: pack.metrics.spacingTiny
    readonly property int spacingSmall: pack.metrics.spacingSmall
    readonly property int spacing: pack.metrics.spacing
    readonly property int spacingLarge: pack.metrics.spacingLarge
    readonly property int spacingHuge: pack.metrics.spacingHuge

    readonly property int radiusSmall: pack.metrics.radiusSmall
    readonly property int radius: pack.metrics.radius
    readonly property int radiusLarge: pack.metrics.radiusLarge
    readonly property int radiusPill: pack.metrics.radiusPill

    readonly property int controlHeight: pack.metrics.controlHeight
    readonly property int controlHeightLarge: pack.metrics.controlHeightLarge
    readonly property int sidebarWidth: pack.metrics.sidebarWidth
    readonly property int sidebarCollapsed: pack.metrics.sidebarCollapsed
    readonly property int iconSize: pack.metrics.iconSize
    readonly property int borderWidth: pack.metrics.borderWidth

    // Тень под карточками. Заметность зависит от стороны темы: на тёмном
    // фоне тень видна хуже, и её приходится сгущать.
    readonly property real shadowBlur: pack.shadow.blur
    readonly property int shadowOffset: pack.shadow.offsetY
    readonly property real shadowOpacity: dark ? pack.shadow.opacityDark
                                               : pack.shadow.opacityLight

    readonly property int animFast: pack.motion.fast
    readonly property int animNormal: pack.motion.normal
    readonly property int animSlow: pack.motion.slow

    // ------------------------------------------------------------ вспомогательное

    function alpha(color, value) {
        return Qt.rgba(color.r, color.g, color.b, value);
    }

    // Для залитых меток цвет фона может быть любым статусным или выбранным
    // пользователем акцентом. Один фиксированный белый текст на жёлтом и
    // светло-зелёном не читается, поэтому выбираем из чёрного и белого тот,
    // у которого выше WCAG-контраст.
    function _linearChannel(value) {
        return value <= 0.04045
               ? value / 12.92
               : Math.pow((value + 0.055) / 1.055, 2.4);
    }

    function relativeLuminance(color) {
        return 0.2126 * _linearChannel(color.r)
             + 0.7152 * _linearChannel(color.g)
             + 0.0722 * _linearChannel(color.b);
    }

    function contrastForeground(color) {
        const luminance = relativeLuminance(color);
        const whiteContrast = 1.05 / (luminance + 0.05);
        const blackContrast = (luminance + 0.05) / 0.05;
        return whiteContrast >= blackContrast ? "#ffffff" : "#000000";
    }

    /* Картинка из набора по имени файла без расширения: `images/logo.svg`
       — это `Theme.image("logo")`. Пусто — набор её не даёт, и место
       занимает то, что было раньше. */
    function image(name) {
        return name && pack.images[name] !== undefined ? pack.images[name] : "";
    }

    function statusColor(status) {
        switch (status) {
        case "completed": return success;
        case "failed":    return danger;
        case "cancelled": return textFaint;
        case "paused":    return warning;
        case "running":   return accent;
        default:          return textMuted;
        }
    }
}
