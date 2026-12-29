pragma Singleton
import QtQuick
import MdaTheme

/*
    Словарь иконок. Свойства здесь — **имена**, а не символы: `Icons.play`
    возвращает "play". Во что имя превратится, решает `AppIcon`:

    * если в наборе оформления есть `icons/play.svg` — рисуется картинка;
    * иначе берётся глиф из приложенного Material Symbols; набор может
      указать собственное семейство и собственные коды символов.

    Разделение нужно, чтобы художник мог заменить любую иконку файлом, не
    трогая ни одной строки разметки. Отдельные иконки можно переопределить
    по одной: остальные останутся шрифтовыми.

    Имена свойств — часть договора с набором оформления: ключи в
    `icons.glyphs` и имена файлов в `icons/` должны совпадать с ними.
*/
QtObject {
    readonly property var glyphs: ThemeSource.tokens.icons.glyphs
    readonly property var files: ThemeSource.tokens.iconFiles
    readonly property bool recolor: ThemeSource.tokens.icons.recolor

    // Правило выбора семейства одно на текст и иконки — Theme.pick.
    readonly property string family: Theme.pick(ThemeSource.tokens.icons.font)

    readonly property bool available: Qt.fontFamilies().indexOf(family) !== -1

    /* Символ шрифта для имени. Пусто — значит, иконки с таким именем нет. */
    function glyph(name) {
        return name && glyphs[name] !== undefined ? glyphs[name] : "";
    }

    /* Файл картинки из набора. Пусто — рисуем глифом. */
    function source(name) {
        return name && files[name] !== undefined ? files[name] : "";
    }

    // Навигация
    readonly property string home:        "home"
    readonly property string queue:       "queue"
    readonly property string history:     "history"
    readonly property string settings:    "settings"
    readonly property string converter:   "converter"
    readonly property string rooms:       "rooms"

    // Действия
    readonly property string paste:       "paste"
    readonly property string clear:       "clear"
    readonly property string cancel:      "cancel"
    readonly property string download:    "download"
    readonly property string play:        "play"
    readonly property string pause:       "pause"
    readonly property string stop:        "stop"
    readonly property string retry:       "retry"
    readonly property string remove:      "remove"
    readonly property string folder:      "folder"
    readonly property string openFile:    "openFile"
    readonly property string copy:        "copy"
    readonly property string search:      "search"
    readonly property string add:         "add"
    readonly property string check:       "check"
    readonly property string chevron:     "chevron"
    readonly property string chevronUp:   "chevronUp"
    readonly property string back:        "back"
    readonly property string forward:     "forward"
    readonly property string more:        "more"
    readonly property string filter:      "filter"
    readonly property string refresh:     "refresh"
    readonly property string save:        "save"
    readonly property string importIcon:  "importIcon"
    readonly property string edit:        "edit"
    readonly property string seekBack:    "seekBack"
    readonly property string seekForward: "seekForward"

    // Состояния и типы
    readonly property string video:       "video"
    readonly property string audio:       "audio"
    readonly property string subtitles:   "subtitles"
    readonly property string link:        "link"
    readonly property string info:        "info"
    readonly property string warning:     "warning"
    readonly property string error:       "error"
    readonly property string success:     "success"
    readonly property string light:       "light"
    readonly property string darkMode:    "darkMode"
    readonly property string lock:        "lock"
    readonly property string network:     "network"
    readonly property string speed:       "speed"
    readonly property string playlist:    "playlist"
    readonly property string clock:       "clock"
    readonly property string image:       "image"
    readonly property string dragDrop:    "dragDrop"
    readonly property string app:         "app"
}
