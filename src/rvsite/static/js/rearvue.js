/*
 * Slideshows that mix images and videos.
 *
 * Inactive slides are only hidden (they keep their space, see rearvue.css), so
 * a video left playing on one would carry on being heard. Pause it as the
 * slideshow moves away. Arrow keys pressed on a focused video should seek it
 * rather than also changing slides.
 */
$(document).on('slide.bs.carousel', '.carousel', function () {
    $(this).find('video[controls]').each(function () {
        this.pause();
    });
});

$(function () {
    $('.carousel video[controls]').on('keydown', function (e) {
        e.stopPropagation();
    });
});
