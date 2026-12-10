// The Ring-Moon Systems Node's feedback widget, shared with rms-website
// (website/feedback). rms-website's copy is a Jekyll template that fills in the
// site's base URL; this copy finds feedback.html next to its own js/ directory.
const FEEDBACK_HTML_URL = new URL("../feedback.html", document.currentScript.src).href;

(function($){

    window.Feedback={
        init:function(){

            if ($("#feedback-tab").length){
                return;
            }

            $("body").append(
                '<button id="feedback-tab">' +
                    '<p>Questions / Feedback</p>' +
                '</button>'
            );

            $("#feedback-tab").on("click",
                function(e){
                    e.preventDefault();
                    Feedback.open();
                }
            );
        },

        // The request loading the form, while it is in flight; null otherwise.
        pendingLoad: null,

        open:function(){
            // The dialog may be open with its form already replaced by the
            // thank-you text, and a second click while the form is loading
            // would otherwise append a second dialog.
            if (
            $("#feedback-modal").length || Feedback.pendingLoad
            ){
                return;
            }

            Feedback.pendingLoad = $.get({
                url: FEEDBACK_HTML_URL,
                // The page using the widget may have global ajax handlers
                // written for its own requests; they are not told about this one.
                global: false,
                success: function(html) {
                    $("body").append(html);

                    $(".feedback-close").click(Feedback.close);
                    $("#feedback-modal").click(function(e){
                        e.stopPropagation();
                    });

                    $("#feedback-form").on("submit", Feedback.submit);
                }
            }).fail(function(jqXHR, textStatus, errorThrown) {
                // close() aborts a load in flight; that is not a failure.
                if (textStatus === 'abort') {
                    return;
                }
                console.error('Failed to load feedback form:', textStatus, errorThrown);
                alert('Unable to load feedback form. Please try again later.');
            }).always(function() {
                Feedback.pendingLoad = null;
            });
         },


        close:function(e){
            if(e){
                e.preventDefault();
            }

            // Closing before the form arrives cancels it, so it never appears.
            if (Feedback.pendingLoad) {
                Feedback.pendingLoad.abort();
            }

            $("#feedback-modal")
                .remove();
        },

        submit:async function(event) {
            event.preventDefault();

            const submittedForm = event.currentTarget;
            // The page the reader is on when they send, which can differ from
            // the one where they opened the form.
            $(submittedForm).find("input[name=location]")
                .val(window.location.href);
            const formData = new FormData($(submittedForm)[0]);
            const encodedBody = new URLSearchParams(formData).toString();

            try {
                const response = await fetch(submittedForm.action, {
                    method: 'POST',
                    credentials: 'omit',
                    headers: {
                        'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8'
                    },
                    body: encodedBody
                });

                const text = await response.text();

                if (!response.ok) {
                    throw new Error(text || `Server responded with status: ${response.status}`);
                }

                // An error from an earlier failed attempt sits outside the
                // content replaced below.
                $(".feedback-error").remove();
                $(".feedback-content").text(
                    'Thank you for making the RMS Node a better site. ' +
                    'If you provided an email address, ' +
                    'a representative will get back to you ' +
                    'as soon as possible.'
                );

            } catch (error) {
                console.error('Submission failed:', error.message);
                $(".feedback-error").remove();

                // The message can be the server's response body, so it is
                // inserted as text, never as markup.
                $(".feedback-body").prepend(
                    $('<div class="feedback-error">')
                        .text(error.message || 'Unable to send feedback.')
                );
            }
        }
    };

    $(function () {
        Feedback.init();
    });

})(jQuery);