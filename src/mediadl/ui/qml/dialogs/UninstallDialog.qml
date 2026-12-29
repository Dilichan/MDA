import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

import themes
import "../components"

/*
    Удалить приложение — вопрос и всё, что при этом решается.

    Спрашивает приложение, а не деинсталлятор. Своё окно деинсталлятор
    рисует средствами Windows: полоса зелёная, кнопки светлые, заголовок
    в цвете системы. Тёмная шапка поверх такого окна выглядела заплаткой,
    а не оформлением, поэтому деинсталлятор работает молча, а разговор
    идёт здесь.

    Данные по умолчанию остаются: галочка снята. Человек, нажавший
    «Удалить», хочет убрать программу, а не потерять историю — вернуть её
    потом будет нечем.
*/
AppDialog {
    id: root

    title: "Удалить MDA"
    iconName: Icons.remove
    preferredWidth: 480

    onOpened: purgeCheck.checked = false

    ColumnLayout {
        width: parent ? parent.width : 420
        spacing: Theme.spacing

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: "Приложение закроется и удалится вместе со своими "
                  + "компонентами: FFmpeg, проигрывателем, Deno и yt-dlp."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontBody
            color: Theme.text
        }

        Text {
            textFormat: Text.PlainText
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: "Скачанные видео и музыка останутся на месте — они лежат "
                  + "в папке загрузок, а не в данных программы."
            font.family: Theme.fontFamily
            font.pixelSize: Theme.fontSmall
            color: Theme.textMuted
        }

        AppCheckBox {
            id: purgeCheck
            text: "Удалить также настройки, историю и cookies"
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.topMargin: Theme.spacingSmall
            Layout.bottomMargin: Theme.spacing
            spacing: Theme.spacingSmall

            AppButton {
                Layout.fillWidth: true
                text: "Удалить MDA"
                iconName: Icons.remove
                variant: "danger"
                onClicked: {
                    root.close();
                    settingsController.uninstall(purgeCheck.checked);
                }
            }
            AppButton {
                Layout.fillWidth: true
                text: "Отмена"
                variant: "danger"
                onClicked: root.close()
            }
        }
    }
}
